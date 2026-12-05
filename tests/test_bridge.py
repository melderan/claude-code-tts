"""Tests for the loopback HTTP bridge: auth, CORS, queue writes, jobs, stop, pause, marks."""

from __future__ import annotations

import json
import stat
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

import pytest

import claude_code_tts.bridge as bridge_mod
import claude_code_tts.config as config_mod
import claude_code_tts.msgqueue as mq
from claude_code_tts.bridge import (
    JOBS,
    Bridge,
    build_marks,
    concat_wavs,
    ensure_token,
    estimated_marks,
    flush_source,
    let_rev,
    split_sentences,
    synthesize_with_marks,
    to_playback_ms,
    write_bridge_message,
)
from claude_code_tts.config import voice_marks

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tts_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every path the bridge touches at a fresh directory."""
    cfg_dir = tmp_path / ".claude-tts"
    cfg_dir.mkdir()
    queue = cfg_dir / "queue"
    monkeypatch.setattr(bridge_mod, "TTS_CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(mq, "QUEUE_DIR", queue)
    monkeypatch.setattr(bridge_mod, "TOKEN_FILE", cfg_dir / "http-token")
    monkeypatch.setattr(config_mod, "TTS_SESSIONS_DIR", cfg_dir / "sessions.d")
    config = {
        "active_persona": "claude-connery",
        "personas": {
            "claude-connery": {
                "description": "warm",
                "speed": 1.8,
                "speed_method": "playback",
                "max_chars": 60,
            },
        },
    }
    monkeypatch.setattr(bridge_mod, "load_raw_config", lambda: config)
    # Fresh registry per test
    JOBS._jobs.clear()
    JOBS._cancel.clear()
    return cfg_dir


class FakeState:
    def __init__(self) -> None:
        self.state: dict = {"paused": False, "audio_pid": None, "current_message": None}
        self.cleared = 0

    def read(self) -> dict:
        return dict(self.state)

    def clear(self) -> None:
        self.cleared += 1
        self.state["current_message"] = None

    def set_paused(self, paused: bool) -> dict:
        # Mirrors daemon.set_paused: a release always clears paused_by.
        self.state["paused"] = paused
        self.state["paused_by"] = "user" if paused else None
        return dict(self.state)


@pytest.fixture
def server(tts_home: Path):
    fake = FakeState()
    logs: list[str] = []
    b = Bridge(
        log_fn=logs.append,
        read_playback_state=fake.read,
        clear_current_message=fake.clear,
        set_paused=fake.set_paused,
        mic_hold_max_s=lambda: 180.0,
    )
    assert b.start({"bind": "127.0.0.1", "port": 0, "allowed_origins": ["https://ok.example"]})
    b.fake = fake  # type: ignore[attr-defined]
    b.logs = logs  # type: ignore[attr-defined]
    yield b
    b.stop()


def call(
    server: Bridge,
    method: str,
    path: str,
    body: dict | None = None,
    token: str | None = "auto",
    origin: str | None = None,
) -> tuple[int, dict, dict]:
    url = f"http://127.0.0.1:{server.port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if token == "auto":
        token = ensure_token()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if origin:
        req.add_header("Origin", origin)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw else {}), dict(e.headers)


def make_wav(path: Path, seconds: float, rate: int = 22050) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return path


# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------


def test_token_created_once_with_mode_600(tts_home: Path) -> None:
    t1 = ensure_token()
    t2 = ensure_token()
    assert t1 == t2 and len(t1) > 20
    mode = stat.S_IMODE((tts_home / "http-token").stat().st_mode)
    assert mode == 0o600


# ---------------------------------------------------------------------------
# Auth and CORS
# ---------------------------------------------------------------------------


def test_health_requires_token(server: Bridge) -> None:
    status, body, _ = call(server, "GET", "/health", token=None)
    assert status == 401
    status, body, _ = call(server, "GET", "/health", token="wrong")
    assert status == 401
    status, body, _ = call(server, "GET", "/health")
    assert status == 200 and body["ok"] is True


def test_unknown_origin_is_refused_even_with_token(server: Bridge) -> None:
    status, _, _ = call(server, "GET", "/health", origin="https://evil.example")
    assert status == 403


def test_allowed_origin_is_echoed(server: Bridge) -> None:
    status, _, headers = call(server, "GET", "/health", origin="https://ok.example")
    assert status == 200
    assert headers["Access-Control-Allow-Origin"] == "https://ok.example"


def test_preflight(server: Bridge) -> None:
    url = f"http://127.0.0.1:{server.port}/speak"
    req = urllib.request.Request(url, method="OPTIONS")
    req.add_header("Origin", "https://ok.example")
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 204
        assert "Authorization" in resp.headers["Access-Control-Allow-Headers"]
    req = urllib.request.Request(url, method="OPTIONS")
    req.add_header("Origin", "https://evil.example")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert exc.value.code == 403


# ---------------------------------------------------------------------------
# Speak, voices, jobs
# ---------------------------------------------------------------------------


def test_voices_lists_personas(server: Bridge) -> None:
    status, body, _ = call(server, "GET", "/voices")
    assert status == 200
    assert body["active"] == "claude-connery"
    assert body["personas"]["claude-connery"]["speed"] == 1.8


def test_speak_writes_queue_file_and_job(server: Bridge, tts_home: Path) -> None:
    status, body, _ = call(
        server,
        "POST",
        "/speak",
        {"text": "Hello there.", "source": "artifact", "label": "cascade", "want_marks": True},
    )
    assert status == 202
    job_id = body["id"]
    files = list((tts_home / "queue").glob("*.json"))
    assert len(files) == 1
    msg = json.loads(files[0].read_text())
    assert msg["id"] == job_id
    assert msg["session_id"] == "browser"
    assert msg["project"] == "artifact:cascade"
    assert msg["source"] == "artifact"
    assert msg["want_marks"] is True
    assert msg["persona"] == "claude-connery"
    assert msg["speed"] == 1.8

    status, job, _ = call(server, "GET", f"/jobs/{job_id}")
    assert status == 200 and job["state"] == "queued"
    assert "updated_at" not in job


def test_speak_for_a_room_announces_the_room(server: Bridge, tts_home: Path) -> None:
    """A bridge client speaking for a room says that room's line, not "<source>:<label> says:"."""
    from claude_code_tts.speakerline import speak_line

    status, _, _ = call(
        server,
        "POST",
        "/speak",
        {"text": "Hi.", "source": "codex-tts", "label": "Codex", "session": "sbx--gpt--house-gpt", "name": "Aster"},
    )
    assert status == 202
    msg = json.loads(next((tts_home / "queue").glob("*.json")).read_text())
    assert msg["session_id"] == "sbx--gpt--house-gpt"
    assert msg["source"] == "codex-tts"
    assert speak_line(msg, ["rooms"]).line == "Aster of House gpt, in room house-gpt"


@pytest.fixture
def room_voices(tts_home: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Two rooms with voices of their own: one from project_personas, one from its session file."""
    config = bridge_mod.load_raw_config()
    for name in ("gpt-gateway-sarah", "house-aster"):
        config["personas"][name] = {"speed": 1.6, "speed_method": "playback", "max_chars": 60}
    config["project_personas"] = {
        "acme--gpt--gateway": "gpt-gateway-sarah",
        "sbx--gpt--house-gpt": "gpt-gateway-sarah",
        "acme--gpt--forge": "retired-persona",
    }
    (tts_home / "sessions.d").mkdir()
    (tts_home / "sessions.d" / "sbx--gpt--house-gpt.json").write_text(json.dumps({"persona": "house-aster"}))
    return config


@pytest.mark.parametrize(
    ("session", "persona"),
    [
        ("acme--gpt--gateway", "gpt-gateway-sarah"),
        ("sbx--gpt--house-gpt", "house-aster"),
        ("acme--gpt--forge", "claude-connery"),
        ("acme--gpt--unnamed", "claude-connery"),
    ],
)
def test_speak_for_a_room_without_a_persona_uses_the_rooms_own(
    server: Bridge, tts_home: Path, room_voices: dict, session: str, persona: str
) -> None:
    """A room's client that sends no persona speaks in its own voice: session file, then
    project_personas, then active_persona; a choice naming no persona in the config is passed over."""
    status, _, _ = call(server, "POST", "/speak", {"text": "Hi.", "source": "codex-tts", "session": session})
    assert status == 202
    msg = json.loads(next((tts_home / "queue").glob("*.json")).read_text())
    assert msg["persona"] == persona
    assert msg["speed"] == room_voices["personas"][persona]["speed"]


def test_speak_persona_in_the_request_wins_over_the_rooms(server: Bridge, tts_home: Path, room_voices: dict) -> None:
    body = {"text": "Hi.", "session": "sbx--gpt--house-gpt", "persona": "claude-connery"}
    assert call(server, "POST", "/speak", body)[0] == 202
    assert json.loads(next((tts_home / "queue").glob("*.json")).read_text())["persona"] == "claude-connery"


@pytest.mark.parametrize(
    ("session", "persona"),
    [("acme--gpt--gateway", "gpt-gateway-sarah"), ("sbx--gpt--house-gpt", "house-aster")],
)
def test_room_voice_speaks_in_the_rooms_own(
    server: Bridge, tts_home: Path, room_voices: dict, session: str, persona: str
) -> None:
    body = {"text": "Hi.", "source": "codex-tts", "session": session, "room_voice": True}
    assert call(server, "POST", "/speak", body)[0] == 202
    assert json.loads(next((tts_home / "queue").glob("*.json")).read_text())["persona"] == persona


@pytest.mark.parametrize("session", ["acme--gpt--forge", "acme--gpt--unnamed"])
def test_room_voice_refuses_a_room_with_none_and_queues_nothing(
    server: Bridge, tts_home: Path, room_voices: dict, session: str
) -> None:
    """codex-tts's rule is the exact voice or none: the active persona is a substitute, so a
    room whose choice names no configured persona, or that has no choice, gets 409."""
    body = {"text": "Hi.", "source": "codex-tts", "session": session, "room_voice": True}
    status, reply, _ = call(server, "POST", "/speak", body)
    assert status == 409
    assert reply == {"error": "this room has no voice of its own", "session": session}
    assert not list((tts_home / "queue").glob("*.json"))


@pytest.mark.parametrize(
    "body",
    [
        {"text": "x", "session": "acme--gpt--gateway", "room_voice": "yes"},
        {"text": "x", "session": "acme--gpt--gateway", "room_voice": 1},
        {"text": "x", "session": "acme--gpt--gateway", "room_voice": True, "persona": "claude-connery"},
        {"text": "x", "room_voice": True},
    ],
)
def test_room_voice_refuses_a_malformed_request(server: Bridge, room_voices: dict, body: dict) -> None:
    assert call(server, "POST", "/speak", body)[0] == 400


def test_room_voice_false_is_the_old_fallback(server: Bridge, tts_home: Path, room_voices: dict) -> None:
    body = {"text": "Hi.", "session": "acme--gpt--unnamed", "room_voice": False}
    assert call(server, "POST", "/speak", body)[0] == 202
    assert json.loads(next((tts_home / "queue").glob("*.json")).read_text())["persona"] == "claude-connery"


@pytest.mark.parametrize(
    "session", ["../x--y", "a--b/c", "browser", "a---b", "a--b--c--d--e--f--g", "a--b c", "é--b"]
)
def test_speak_refuses_a_session_that_is_not_a_room(server: Bridge, session: str) -> None:
    assert call(server, "POST", "/speak", {"text": "x", "session": session})[0] == 400


def test_speak_refuses_a_long_name(server: Bridge) -> None:
    assert call(server, "POST", "/speak", {"text": "x", "session": "a--b--c", "name": "n" * 65})[0] == 400


def test_speak_speed_replaces_the_personas_for_one_block(server: Bridge, tts_home: Path) -> None:
    """A page's own speed control: the block carries it, the next block without it does not."""
    queue = tts_home / "queue"
    assert call(server, "POST", "/speak", {"text": "fast", "speed": 2.5})[0] == 202
    (fast,) = [json.loads(f.read_text()) for f in queue.glob("*.json")]
    assert fast["speed"] == 2.5
    for f in queue.glob("*.json"):
        f.unlink()
    assert call(server, "POST", "/speak", {"text": "as before"})[0] == 202
    (plain,) = [json.loads(f.read_text()) for f in queue.glob("*.json")]
    assert plain["persona"] == "claude-connery" and plain["speed"] == 1.8


@pytest.mark.parametrize("speed", [0.4, 4.1, -1, "2", True, [2]])
def test_speak_refuses_a_speed_out_of_range_and_queues_nothing(server: Bridge, tts_home: Path, speed: object) -> None:
    status, body, _ = call(server, "POST", "/speak", {"text": "x", "speed": speed})
    assert status == 400 and body["speed"] == speed
    assert not list((tts_home / "queue").glob("*.json"))


def test_speak_validation(server: Bridge) -> None:
    assert call(server, "POST", "/speak", {"text": ""})[0] == 400
    assert call(server, "POST", "/speak", {"text": "x", "persona": "nope"})[0] == 400
    status, body, _ = call(server, "POST", "/speak", {"text": "y" * 61})
    assert status == 413 and body["max_chars"] == 60
    assert call(server, "GET", "/jobs/nothere")[0] == 404
    assert call(server, "GET", "/nowhere")[0] == 404


def test_job_state_follows_daemon_updates(server: Bridge) -> None:
    _, body, _ = call(server, "POST", "/speak", {"text": "Hi.", "source": "artifact"})
    JOBS.update(body["id"], state="playing", started_at=1.0, offset_ms=0, duration_ms=500)
    _, job, _ = call(server, "GET", f"/jobs/{body['id']}")
    assert job["state"] == "playing" and job["duration_ms"] == 500


# ---------------------------------------------------------------------------
# Stop
# ---------------------------------------------------------------------------


def test_stop_flushes_only_its_source(server: Bridge, tts_home: Path) -> None:
    _, a, _ = call(server, "POST", "/speak", {"text": "one", "source": "artifact"})
    _, b, _ = call(server, "POST", "/speak", {"text": "two", "source": "artifact"})
    # A room's message, written like a hook does, has no source.
    room = tts_home / "queue" / "9.0_room.json"
    room.write_text(
        json.dumps(
            {"id": "room", "timestamp": 9.0, "text": "room", "session_id": "s", "project": "p"}
        )
    )
    status, body, _ = call(server, "POST", "/stop", {"source": "artifact"})
    assert status == 200
    assert body == {"flushed": 2, "stopped_current": False}
    remaining = [p.name for p in (tts_home / "queue").glob("*.json")]
    assert remaining == ["9.0_room.json"]
    assert JOBS.state(a["id"]) == "cancelled"
    assert JOBS.state(b["id"]) == "cancelled"


def test_stop_cancels_playing_message_of_same_source(server: Bridge) -> None:
    fake = server.fake  # type: ignore[attr-defined]
    fake.state["audio_pid"] = 4242
    fake.state["current_message"] = {"id": "cur", "source": "artifact", "text": "x"}
    JOBS.create("cur", source="artifact")
    _, body, _ = call(server, "POST", "/stop", {"source": "artifact"})
    assert body["stopped_current"] is True
    # The play loop consumes the cancel request; it is not applied here.
    assert JOBS.take_cancel("cur") is True
    assert fake.cleared == 0


def test_stop_clears_paused_message_of_same_source(server: Bridge) -> None:
    fake = server.fake  # type: ignore[attr-defined]
    fake.state["audio_pid"] = None
    fake.state["current_message"] = {"id": "cur", "source": "artifact", "text": "x"}
    JOBS.create("cur", source="artifact")
    _, body, _ = call(server, "POST", "/stop", {"source": "artifact"})
    assert body["stopped_current"] is True
    assert fake.cleared == 1
    assert JOBS.state("cur") == "cancelled"


def test_stop_leaves_a_room_message_alone(server: Bridge) -> None:
    fake = server.fake  # type: ignore[attr-defined]
    fake.state["audio_pid"] = 4242
    fake.state["current_message"] = {"session_id": "room", "text": "x"}
    _, body, _ = call(server, "POST", "/stop", {"source": "artifact"})
    assert body["stopped_current"] is False
    assert fake.cleared == 0


# ---------------------------------------------------------------------------
# Lane and job listing
# ---------------------------------------------------------------------------


def test_speak_background_lane_is_written_and_validated(server: Bridge, tts_home: Path) -> None:
    status, body, _ = call(server, "POST", "/speak", {"text": "slow read", "lane": "background"})
    assert status == 202
    files = list((tts_home / "queue").glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text())["lane"] == "background"
    assert JOBS.get(body["id"])["lane"] == "background"  # type: ignore[index]
    status, body, _ = call(server, "POST", "/speak", {"text": "plain"})
    assert status == 202
    msgs = [json.loads(f.read_text()) for f in (tts_home / "queue").glob("*.json")]
    assert sum("lane" in m for m in msgs) == 1, "no lane means no lane key, as a hook writes"
    status, body, _ = call(server, "POST", "/speak", {"text": "x", "lane": "urgent"})
    assert status == 400 and body["lane"] == "urgent"


def test_speak_now_lane_is_written_and_tells_the_daemon(server: Bridge, tts_home: Path) -> None:
    calls: list[int] = []
    server._server.preempt = lambda: calls.append(1)  # type: ignore[union-attr]
    status, body, _ = call(server, "POST", "/speak", {"text": "clicked", "lane": "now"})
    assert status == 202
    assert [json.loads(f.read_text())["lane"] for f in (tts_home / "queue").glob("*.json")] == ["now"]
    assert calls == [1]


def test_stop_cancels_a_read_a_click_cut_off(server: Bridge, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page's background read cut off by its own click must not resume after Stop."""
    writes: list[dict] = []
    monkeypatch.setattr(bridge_mod, "write_playback_state", lambda **kw: writes.append(kw))
    JOBS.create("bg1", source="hear")
    server.fake.state["preempted_message"] = {"id": "bg1", "source": "hear", "text": "x"}  # type: ignore[attr-defined]
    _, body, _ = call(server, "POST", "/stop", {"source": "hear"})
    assert body["stopped_current"] is True
    assert writes == [{"preempted_message": None}]
    assert JOBS.state("bg1") == "cancelled"
    writes.clear()
    server.fake.state["preempted_message"] = {"id": "r1", "source": "other", "text": "x"}  # type: ignore[attr-defined]
    call(server, "POST", "/stop", {"source": "hear"})
    assert writes == [], "another source's cut-off message is left alone"


def test_speak_now_lane_under_a_recording_waits_without_a_cut(server: Bridge, tts_home: Path) -> None:
    calls: list[int] = []
    server._server.preempt = lambda: calls.append(1)  # type: ignore[union-attr]
    server.fake.state.update(paused=True, paused_by="mic", paused_since=1.0)  # type: ignore[attr-defined]
    status, _, _ = call(server, "POST", "/speak", {"text": "clicked", "lane": "now"})
    assert status == 202
    assert calls == [], "nothing may play during a recording, so nothing is cut for it"


def test_jobs_listed_by_source_oldest_first(server: Bridge) -> None:
    _, a, _ = call(server, "POST", "/speak", {"text": "one", "source": "page"})
    _, b, _ = call(server, "POST", "/speak", {"text": "two", "source": "page"})
    call(server, "POST", "/speak", {"text": "other", "source": "other"})
    status, body, _ = call(server, "GET", "/jobs?source=page")
    assert status == 200
    assert body["source"] == "page"
    assert [j["id"] for j in body["jobs"]] == [a["id"], b["id"]]
    assert all("updated_at" not in j and "created_at" in j for j in body["jobs"])
    status, body, _ = call(server, "GET", "/jobs?source=nobody")
    assert status == 200 and body["jobs"] == []
    status, body, _ = call(server, "GET", "/jobs")
    assert status == 400


# ---------------------------------------------------------------------------
# Pause
# ---------------------------------------------------------------------------


def test_pause_get_reports_the_hold(server: Bridge) -> None:
    status, body, _ = call(server, "GET", "/pause")
    assert status == 200
    assert body == {"paused": False, "paused_by": None, "held_since": None, "held_until": None,
                    "let_through": [], "mic_held": False, "speaking": False, "current": {},
                    "output_device": None, "held_for_s": None, "unheard": 0, "hold_cost": {},
                    "reel_ready": False, "reel_last_at": None, "meeting": None, "paused_from": None,
                    "let_rev": let_rev({}, voice_marks())}
    server.fake.state.update(  # type: ignore[attr-defined]
        paused=True,
        paused_by="mic",
        paused_since=1_800_000_000.0,
        audio_pid=None,
        current_message={"id": "abc", "source": "page", "project": "page:brief", "text": "x"},
    )
    status, body, _ = call(server, "GET", "/pause")
    assert status == 200
    assert body["paused"] is True and body["paused_by"] == "mic"
    assert body["current"] == {"id": "abc", "source": "page", "project": "page:brief"}
    # A mic hold carries its start and the moment the daemon's cap (180 s here) lets it go,
    # so a page can grey Resume while a recording holds the floor (JMO, 2026-10-02).
    assert body["held_since"] == "2027-01-15T08:00:00Z"
    assert body["held_until"] == "2027-01-15T08:03:00Z"


def test_pause_get_a_persons_hold_has_a_start_and_no_bound(server: Bridge) -> None:
    server.fake.state.update(paused=True, paused_by="user", paused_since=1_800_000_000.0)  # type: ignore[attr-defined]
    status, body, _ = call(server, "GET", "/pause")
    assert status == 200
    assert body["held_since"] == "2027-01-15T08:00:00Z" and body["held_until"] is None
    assert body["paused_from"] is None  # a writer from before 9.83.0 named nothing
    server.fake.state["paused_from"] = {"what": "claude-tts pause", "pid": 42, "host": "mac"}  # type: ignore[attr-defined]
    _, body, _ = call(server, "GET", "/pause")
    assert body["paused_from"] == "claude-tts pause, pid 42, on mac"
    # a hold recorded by a daemon from before paused_since existed: held, times unknown
    server.fake.state.pop("paused_since")  # type: ignore[attr-defined]
    _, body, _ = call(server, "GET", "/pause")
    assert body["paused"] is True and body["held_since"] is None and body["held_until"] is None


def test_pause_post_without_body_toggles(server: Bridge) -> None:
    status, body, _ = call(server, "POST", "/pause", {})
    assert status == 200
    assert body["paused"] is True and body["paused_by"] == "user" and body["changed"] is True
    assert server.fake.state["paused"] is True  # type: ignore[attr-defined]
    status, body, _ = call(server, "POST", "/pause", {})
    assert body["paused"] is False and body["paused_by"] is None and body["changed"] is True
    assert any("Bridge paused" in line for line in server.logs)  # type: ignore[attr-defined]
    assert any("Bridge resumed" in line for line in server.logs)  # type: ignore[attr-defined]


def test_pause_post_sets_and_reports_no_change(server: Bridge) -> None:
    status, body, _ = call(server, "POST", "/pause", {"paused": True})
    assert body["paused"] is True and body["changed"] is True
    status, body, _ = call(server, "POST", "/pause", {"paused": True})
    assert status == 200
    assert body["paused"] is True and body["changed"] is False
    status, body, _ = call(server, "POST", "/pause", {"paused": "yes"})
    assert status == 400


def test_pause_during_a_click_through_a_hold_stops_the_read_and_keeps_the_hold(
    server: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JMO, D112 B: Pause on a page, like the hotkey, stops the read instead of releasing everyone."""
    stopped: list[str] = []
    monkeypatch.setattr(bridge_mod, "stop_read", stopped.append)
    server.fake.state.update(  # type: ignore[attr-defined]
        paused=True,
        paused_by="user",
        paused_since=100.0,
        current_message={"id": "j1", "session_id": "browser", "lane": "now", "timestamp": 101.0, "source": "hear"},
    )
    for body in ({}, {"paused": True}):
        status, reply, _ = call(server, "POST", "/pause", body)
        assert status == 200
        assert reply["paused"] is True and reply["changed"] is False and reply["stopped_read"] == "j1"
    assert stopped == ["j1", "j1"]
    assert server.fake.state["paused"] is True  # type: ignore[attr-defined]
    status, reply, _ = call(server, "POST", "/pause", {"paused": False})
    assert reply["paused"] is False and "stopped_read" not in reply, "an explicit release still releases"
    assert stopped == ["j1", "j1"]


def test_pause_resume_releases_a_mic_hold(server: Bridge) -> None:
    server.fake.state.update(paused=True, paused_by="mic")  # type: ignore[attr-defined]
    status, body, _ = call(server, "POST", "/pause", {"paused": False})
    assert status == 200
    assert body["paused"] is False and body["paused_by"] is None
    assert server.fake.state["paused_by"] is None  # type: ignore[attr-defined]


def test_pause_needs_token(server: Bridge) -> None:
    status, _, _ = call(server, "POST", "/pause", {}, token=None)
    assert status == 401
    assert server.fake.state["paused"] is False  # type: ignore[attr-defined]


def _queue_hook_message(queue: Path, msg_id: str, ts: float) -> None:
    queue.mkdir(parents=True, exist_ok=True)
    (queue / f"{ts}_{msg_id}.json").write_text(
        json.dumps({"id": msg_id, "timestamp": ts, "text": msg_id, "session_id": "a--claude--tts"})
    )


def test_queue_drop_drops_everything_and_keeps_the_hold(server: Bridge, tts_home: Path) -> None:
    queue = tts_home / "queue"
    _queue_hook_message(queue, "h1", 1.0)
    _queue_hook_message(queue, "h2", 2.0)
    page = write_bridge_message("page", persona="p", persona_config={}, source="hear")
    server.fake.state.update(paused=True, paused_by="user")  # type: ignore[attr-defined]
    removed: list[str] = []
    stop = threading.Event()

    def daemon_pass() -> None:
        # The daemon's own step: drop-all controls are taken at the top of every pass.
        while not stop.is_set():
            mq.apply_drop_all(mq.scan(), on_removed=lambda m: removed.append(str(m["id"])))
            time.sleep(0.02)

    t = threading.Thread(target=daemon_pass)
    t.start()
    try:
        status, body, _ = call(server, "POST", "/queue/drop")
    finally:
        stop.set()
        t.join()
    assert status == 200
    assert body == {"dropped": 3, "taken": True}
    assert sorted(removed) == sorted(["h1", "h2", page["id"]])
    assert list(queue.glob("*.json")) == []
    assert server.fake.state["paused"] is True  # type: ignore[attr-defined]


def test_queue_drop_without_a_daemon_leaves_the_control_waiting(
    server: Bridge, tts_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge_mod, "DROP_WAIT_S", 0.1)
    _queue_hook_message(tts_home / "queue", "h1", 1.0)
    status, body, _ = call(server, "POST", "/queue/drop", {})
    assert status == 200
    assert body == {"dropped": 1, "taken": False}
    controls = [m for m in mq.scan() if mq.is_drop_all(m)]
    assert [c["drop_ids"] for c in controls] == [["h1"]]


def test_queue_drop_on_an_empty_queue_writes_nothing(server: Bridge, tts_home: Path) -> None:
    status, body, _ = call(server, "POST", "/queue/drop")
    assert status == 200
    assert body == {"dropped": 0, "taken": True}
    assert mq.scan() == []


def test_queue_drop_needs_token(server: Bridge, tts_home: Path) -> None:
    _queue_hook_message(tts_home / "queue", "h1", 1.0)
    status, _, _ = call(server, "POST", "/queue/drop", token=None)
    assert status == 401
    assert [m["id"] for m in mq.scan()] == ["h1"]


def test_flush_source_direct(tts_home: Path) -> None:
    write_bridge_message("a", persona="p", persona_config={}, source="x")
    write_bridge_message("b", persona="p", persona_config={}, source="y")
    assert flush_source("x") == 1
    assert len(list((tts_home / "queue").glob("*.json"))) == 1


# ---------------------------------------------------------------------------
# Marks
# ---------------------------------------------------------------------------


def test_split_sentences() -> None:
    assert split_sentences("One. Two!  Three? Four") == ["One.", "Two!", "Three?", "Four"]
    assert split_sentences('He said "stop." Then left.') == ['He said "stop."', "Then left."]
    assert split_sentences("no punctuation at all") == ["no punctuation at all"]
    assert split_sentences("v9.11.2 is out. Yes.") == ["v9.11.2 is out.", "Yes."]


def test_build_marks_words_share_sentence_by_length() -> None:
    marks = build_marks(["ab cd.", "e"], [1.0, 0.5])
    assert marks["sentence_timing"] == "exact"
    assert marks["word_timing"] == "estimated"
    assert [s["start_ms"] for s in marks["sentences"]] == [0, 1000]
    assert marks["sentences"][1]["end_ms"] == 1500
    words = marks["words"]
    assert [w["text"] for w in words] == ["ab", "cd.", "e"]
    assert [w["c"] for w in words] == [0, 3, 7]
    assert [s["c"] for s in marks["sentences"]] == [0, 7]
    assert words[0]["start_ms"] == 0 and words[0]["end_ms"] == 400
    assert words[1]["start_ms"] == 400 and words[1]["end_ms"] == 1000
    assert words[2]["s"] == 1 and words[2]["start_ms"] == 1000


def test_concat_wavs_and_mismatch(tmp_path: Path) -> None:
    a = make_wav(tmp_path / "a.wav", 0.5)
    b = make_wav(tmp_path / "b.wav", 0.25)
    out = tmp_path / "out.wav"
    assert concat_wavs([a, b], out)
    assert abs(bridge_mod.wav_duration_seconds(out) - 0.75) < 0.001
    c = make_wav(tmp_path / "c.wav", 0.1, rate=16000)
    assert concat_wavs([a, c], tmp_path / "bad.wav") is False


def test_synthesize_with_marks_exact_sentences(tmp_path: Path) -> None:
    durations = {"First one.": 1.0, "Second.": 0.5}

    def gen(chunk: str, path: Path) -> bool:
        make_wav(path, durations[chunk])
        return True

    out = tmp_path / "speech.wav"
    marks = synthesize_with_marks("First one. Second.", gen, out, playback_speed=2.0)
    assert marks is not None
    assert out.exists()
    assert abs(bridge_mod.wav_duration_seconds(out) - 1.5) < 0.001
    # Playback at 2x halves the listening time.
    assert [s["end_ms"] for s in marks["sentences"]] == [500, 750]
    assert not list(tmp_path.glob("speech_part*.wav"))


def test_synthesize_with_marks_single_sentence(tmp_path: Path) -> None:
    def gen(chunk: str, path: Path) -> bool:
        make_wav(path, 0.3)
        return True

    out = tmp_path / "speech.wav"
    marks = synthesize_with_marks("Just one", gen, out)
    assert marks is not None and out.exists()
    assert marks["sentences"][0]["end_ms"] == 300


def test_synthesize_with_marks_failure_returns_none(tmp_path: Path) -> None:
    calls: list[str] = []

    def gen(chunk: str, path: Path) -> bool:
        calls.append(chunk)
        if chunk.startswith("Bad"):
            return False
        make_wav(path, 0.2)
        return True

    out = tmp_path / "speech.wav"
    assert synthesize_with_marks("Good. Bad.", gen, out) is None
    assert not list(tmp_path.glob("*.wav"))


def test_estimated_marks_and_playback_ms() -> None:
    marks = estimated_marks("A single run.", 3.0, playback_speed=1.5)
    assert marks["sentence_timing"] == "estimated"
    assert marks["sentences"][0]["end_ms"] == 2000
    assert to_playback_ms(3.0, 1.5, "playback") == 2000
    assert to_playback_ms(3.0, 1.5, "length_scale") == 3000


# ---------------------------------------------------------------------------
# Registry housekeeping
# ---------------------------------------------------------------------------


def test_evict_finished_only_after_ttl() -> None:
    JOBS._jobs.clear()
    JOBS.create("old", source="x")
    JOBS.update("old", state="done")
    JOBS.create("live", source="x")
    JOBS.update("live", state="playing")
    JOBS._jobs["old"]["updated_at"] -= 1000
    JOBS._jobs["live"]["updated_at"] -= 1000
    assert JOBS.evict_finished(ttl=300) == 1
    assert JOBS.get("old") is None
    assert JOBS.get("live") is not None
    JOBS.update("missing", state="done")  # unknown ids are ignored
    assert JOBS.state(None) is None


def test_marks_offsets_follow_the_submitted_text() -> None:
    text = "See #339.   Then  PR #1223 lands."
    sentences = split_sentences(text)
    marks = build_marks(sentences, [1.0, 1.0], text=text)
    # Offsets index the original text, whitespace runs included.
    for w in marks["words"]:
        assert text[w["c"] : w["c"] + len(w["text"])] == w["text"]
    for s in marks["sentences"]:
        assert text[s["c"] : s["c"] + len(s["text"])] == s["text"]
    assert marks["sentences"][1]["c"] == text.index("Then")


# --- The selective hold: POST /pause {"let": [...]} (JMO 2026-10-02) ---


class FakeHoldState(FakeState):
    def set_paused(self, paused: bool) -> dict:
        super().set_paused(paused)
        if not paused:
            self.state.pop("let_through", None)
            self.state.pop("mic_held", None)
        return dict(self.state)

    def set_let_through(self, rooms: list[str]) -> dict:
        # Mirrors state.hold: a hand hold on everyone, these rooms play on.
        self.state.update(paused=True, paused_by="user", let_through=list(rooms))
        return dict(self.state)


@pytest.fixture
def held_server(tts_home: Path):
    fake = FakeHoldState()
    logs: list[str] = []
    b = Bridge(
        log_fn=logs.append,
        read_playback_state=fake.read,
        clear_current_message=fake.clear,
        set_paused=fake.set_paused,
        set_let_through=fake.set_let_through,
    )
    assert b.start({"bind": "127.0.0.1", "port": 0, "allowed_origins": ["https://ok.example"]})
    b.fake = fake  # type: ignore[attr-defined]
    b.logs = logs  # type: ignore[attr-defined]
    yield b
    b.stop()


def test_pause_let_holds_everyone_and_names_the_rooms(held_server: Bridge) -> None:
    status, body, _ = call(held_server, "POST", "/pause", {"let": ["tts", "jmo", "tts"]})
    assert status == 200
    assert body["paused"] is True and body["paused_by"] == "user"
    assert body["let_through"] == ["tts", "jmo"] and body["mic_held"] is False and body["changed"] is True
    status, body, _ = call(held_server, "POST", "/pause", {"let": ["tts", "jmo"]})
    assert body["changed"] is False
    status, body, _ = call(held_server, "GET", "/pause")
    assert body["let_through"] == ["tts", "jmo"]
    assert any("letting tts, jmo through" in line for line in held_server.logs)  # type: ignore[attr-defined]


def test_pause_let_replaces_the_list_and_release_clears_it(held_server: Bridge) -> None:
    call(held_server, "POST", "/pause", {"let": ["tts"]})
    status, body, _ = call(held_server, "POST", "/pause", {"let": ["jmo"]})
    assert body["let_through"] == ["jmo"] and body["changed"] is True
    status, body, _ = call(held_server, "POST", "/pause", {"paused": False})
    assert body["paused"] is False and body["let_through"] == []
    assert "let_through" not in held_server.fake.state  # type: ignore[attr-defined]


def test_pause_let_rejects_bad_shapes(held_server: Bridge) -> None:
    assert call(held_server, "POST", "/pause", {"let": "tts"})[0] == 400
    assert call(held_server, "POST", "/pause", {"let": ["bad room!"]})[0] == 400
    assert call(held_server, "POST", "/pause", {"let": ["x"] * 33})[0] == 400
    assert call(held_server, "POST", "/pause", {"paused": False, "let": ["tts"]})[0] == 400
    assert held_server.fake.state["paused"] is False  # type: ignore[attr-defined]


def test_pause_let_without_the_hook_is_501(server: Bridge) -> None:
    assert call(server, "POST", "/pause", {"let": ["tts"]})[0] == 501


def test_pause_view_shows_a_recording_under_the_hold(held_server: Bridge) -> None:
    held_server.fake.state.update(paused=True, paused_by="user", let_through=["tts"], mic_held=True)  # type: ignore[attr-defined]
    status, body, _ = call(held_server, "GET", "/pause")
    assert body["mic_held"] is True and body["let_through"] == ["tts"]


# --- GET /queue?by=room: how far behind each friend is ---


def test_queue_by_room_counts_ages_and_marks_held() -> None:
    from claude_code_tts.bridge import queue_by_room

    now = 1_800_000_000.0
    msgs = [
        {"session_id": "alice--claude--notes", "timestamp": now - 611, "text": "a"},
        {"session_id": "alice--claude--notes", "timestamp": now - 10, "text": "b"},
        {"session_id": "alice--claude--claude-code-tts", "timestamp": now - 154, "text": "c"},
        {"session_id": "browser", "source": "hear", "timestamp": now - 5, "text": "d"},
        {"type": "control", "session_id": "system", "pre_action": "supersede", "timestamp": now - 1000},
    ]
    state = {"paused": True, "paused_by": "user", "let_through": ["tts"]}
    view = queue_by_room(msgs, state, now=now)
    assert view["by"] == "room" and view["paused"] is True and view["total"] == 4
    assert [r["room"] for r in view["rooms"]] == ["notes", "tts", "hear"], "oldest first, control not counted"
    notes, tts, hear = view["rooms"]
    from claude_code_tts.bridge import _rfc3339

    assert notes == {"room": "notes", "queued": 2, "oldest_queued_at": _rfc3339(now - 611),
                     "oldest_age_s": 611, "held": True}
    assert tts["queued"] == 1 and tts["oldest_age_s"] == 154 and tts["held"] is False
    assert hear["held"] is True and hear["queued"] == 1
    assert queue_by_room([], {"paused": False}, now=now) == {"by": "room", "paused": False, "total": 0, "rooms": []}


def test_queue_route_reads_the_queue_dir(server: Bridge) -> None:
    status, body, _ = call(server, "GET", "/queue")
    assert status == 200 and body["rooms"] == [] and body["total"] == 0
    call(server, "POST", "/speak", {"text": "one for the page", "source": "hear"})
    status, body, _ = call(server, "GET", "/queue?by=room")
    assert status == 200 and body["total"] == 1
    assert body["rooms"][0]["room"] == "hear" and body["rooms"][0]["held"] is False
    assert call(server, "GET", "/queue?by=persona")[0] == 400
    assert call(server, "GET", "/queue", token=None)[0] == 401


def test_a_polled_read_that_answered_is_not_logged_anything_else_is(server: Bridge) -> None:
    """2026-10-23: 61,598 of 67,299 daemon.log lines were `GET /pause ... 200` from a page's poll."""
    assert call(server, "GET", "/pause")[0] == 200
    assert call(server, "GET", "/queue?by=room")[0] == 200
    assert not [ln for ln in server.logs if ln.startswith("http ")]  # type: ignore[attr-defined]
    assert call(server, "GET", "/pause", token=None)[0] == 401
    assert call(server, "POST", "/pause", body={"paused": True})[0] == 200
    lines = [ln for ln in server.logs if ln.startswith("http ")]  # type: ignore[attr-defined]
    assert [("GET /pause" in ln and " 401 " in ln, "POST /pause" in ln) for ln in lines] == [
        (True, False), (False, True)]


@pytest.fixture
def voice_server(tts_home: Path):
    """A bridge whose room switch is a dict: the route's contract, not roomvoice's (test_roomvoice.py)."""
    rooms: dict[str, bool] = {"jmo": False}
    calls: list[tuple[str, bool | None]] = []

    def room_voice(room: str, on: bool | None) -> dict | None:
        calls.append((room, on))
        if room not in rooms:
            return None
        if on is not None:
            rooms[room] = on
        return {"room": room, "on": rooms[room], "audible": rooms[room], "reasons": [], "sessions": []}

    fake = FakeState()
    logs: list[str] = []
    b = Bridge(log_fn=logs.append, read_playback_state=fake.read, clear_current_message=fake.clear,
               set_paused=fake.set_paused, room_voice=room_voice)
    assert b.start({"bind": "127.0.0.1", "port": 0, "allowed_origins": ["https://ok.example"]})
    b.calls = calls  # type: ignore[attr-defined]
    b.logs = logs  # type: ignore[attr-defined]
    yield b
    b.stop()


@pytest.fixture
def held_voice_server(tts_home: Path):
    """A held bridge with a room switch: hear's box (POST /pause let) and /voice on one daemon."""
    rooms: dict[str, bool] = {"jmo": False, "tts": True}
    fake = FakeHoldState()
    logs: list[str] = []

    def room_voice(room: str, on: bool | None) -> dict | None:
        if room not in rooms:
            return None
        if on is not None:
            rooms[room] = on
        return {"room": room, "on": rooms[room], "audible": rooms[room], "reasons": [], "sessions": []}

    def voice_marks() -> list:  # what config.voice_marks reads from the session files, for these rooms
        return sorted([room, not on] for room, on in rooms.items())

    b = Bridge(log_fn=logs.append, read_playback_state=fake.read, clear_current_message=fake.clear,
               set_paused=fake.set_paused, set_let_through=fake.set_let_through, room_voice=room_voice,
               voice_marks=voice_marks)
    assert b.start({"bind": "127.0.0.1", "port": 0, "allowed_origins": ["https://ok.example"]})
    b.rooms = rooms  # type: ignore[attr-defined]
    b.logs = logs  # type: ignore[attr-defined]
    b.fake = fake  # type: ignore[attr-defined]
    yield b
    b.stop()


def _rev(b: Bridge) -> str:
    return str(call(b, "GET", "/pause")[1]["let_rev"])


def test_a_stale_let_list_sent_with_its_rev_cannot_turn_a_muted_room_back_on(held_voice_server: Bridge) -> None:
    """codex-tts, 12-04, on 9.98.0: a page's old list must not be a reactivation command."""
    rooms, fake = held_voice_server.rooms, held_voice_server.fake  # type: ignore[attr-defined]
    rooms["jmo"] = True
    status, body, _ = call(held_voice_server, "POST", "/pause", {"let": ["jmo", "tts"]})
    assert status == 200
    page_rev = _rev(held_voice_server)
    assert page_rev == body["let_rev"], "the POST reply carries the revision a GET gives"
    # `claude-tts mute --room jmo` after the page read: the room is muted and off the list.
    rooms["jmo"] = False
    fake.state["let_through"] = ["tts"]
    status, body, _ = call(held_voice_server, "POST", "/pause", {"let": ["jmo", "tts"], "let_rev": page_rev})
    assert status == 409 and body["changed"] is False and body["let_through"] == ["tts"]
    assert body["let_rev"] != page_rev, "the refusal hands back the revision to read again"
    assert rooms["jmo"] is False and fake.state["let_through"] == ["tts"], "nothing was written"
    assert any("stale let_rev" in ln for ln in held_voice_server.logs)  # type: ignore[attr-defined]
    # Read again and choose again: the person ticking jmo now is heard.
    status, body, _ = call(held_voice_server, "POST", "/pause", {"let": ["tts", "jmo"], "let_rev": body["let_rev"]})
    assert status == 200 and body["voice_on"] == ["jmo"] and rooms["jmo"] is True


def test_a_mute_of_a_room_not_on_the_list_still_moves_the_rev(held_voice_server: Bridge) -> None:
    """The page saw jmo unmuted and held; a mute since must refuse the page's tick, not be undone by it."""
    rooms = held_voice_server.rooms  # type: ignore[attr-defined]
    rooms["jmo"] = True
    call(held_voice_server, "POST", "/pause", {"let": ["tts"]})
    page_rev = _rev(held_voice_server)
    rooms["jmo"] = False  # `claude-tts mute` in room jmo; the list did not name it, so the list is unchanged
    status, _, _ = call(held_voice_server, "POST", "/pause", {"let": ["tts", "jmo"], "let_rev": page_rev})
    assert status == 409 and rooms["jmo"] is False


def test_a_let_with_no_rev_turns_no_voice_on_and_leaves_a_muted_room_off_the_list(held_voice_server: Bridge) -> None:
    """codex-tts, 12-05: the legacy path stays a hold, never a reactivation."""
    rooms = held_voice_server.rooms  # type: ignore[attr-defined]
    status, body, _ = call(held_voice_server, "POST", "/pause", {"let": ["jmo", "tts", "browser"]})
    assert status == 200 and body["let_through"] == ["tts", "browser"], "a name with no switch is kept"
    assert body["voice_on"] == [] and body["left_muted"] == ["jmo"] and rooms["jmo"] is False
    assert any("Bridge left jmo muted and off the list" in ln for ln in held_voice_server.logs)  # type: ignore[attr-defined]


def test_a_mute_forced_between_the_read_and_the_write_is_never_undone(
    held_voice_server: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """codex-tts, 12-05: the compare and the write are one step against every mute (config.voice_lock)."""
    import claude_code_tts.bridge as bridge_mod
    from claude_code_tts.config import voice_lock

    rooms, fake = held_voice_server.rooms, held_voice_server.fake  # type: ignore[attr-defined]
    rooms["jmo"] = True
    call(held_voice_server, "POST", "/pause", {"let": ["jmo", "tts"]})
    page_rev = _rev(held_voice_server)
    asking = threading.Event()

    def watched_lock(*a: object, **kw: object):  # the bridge's own lock, marking the moment it asks
        asking.set()
        return voice_lock(*a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(bridge_mod, "voice_lock", watched_lock)
    result: dict = {}
    with voice_lock():  # a mute in progress holds the lock
        t = threading.Thread(target=lambda: result.update(r=call(
            held_voice_server, "POST", "/pause", {"let": ["jmo", "tts"], "let_rev": page_rev})))
        t.start()
        assert asking.wait(5), "the POST reached the lock"
        assert t.is_alive() and "r" not in result, "and waits there while the mute holds it"
        rooms["jmo"] = False  # the mute lands: muted, and off the list
        fake.state["let_through"] = ["tts"]
    t.join(10)
    status, body, _ = result["r"]
    assert status == 409 and rooms["jmo"] is False and fake.state["let_through"] == ["tts"]


def test_the_installers_global_mute_moves_the_rev_so_a_stale_let_turns_no_voice_on(
    tts_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """codex-tts, 12-05 (53be): a page reads the list, the installer menu's toggle mutes everyone, the old POST comes.

    The room has no flag of its own, so the global `muted` is its mute (roomvoice._muted). The
    revision is read from the real files (config.voice_marks), the toggle is the installer's own.
    """
    import claude_code_tts.install as install_mod
    from claude_code_tts import roomvoice

    cfg = tts_home / "config.json"
    cfg.write_text(json.dumps({"muted": False}))
    monkeypatch.setattr(config_mod, "TTS_CONFIG_FILE", cfg)
    monkeypatch.setattr(install_mod, "TTS_CONFIG_FILE", cfg)
    monkeypatch.setattr(install_mod, "TTS_SESSIONS_DIR", tts_home / "sessions.d")
    (tts_home / "sessions.d").mkdir()
    config_mod.session_file("jmo").write_text(json.dumps({"persona": "claude-connery"}))

    def room_voice(room: str, on: bool | None) -> dict | None:
        if room != "jmo":
            return None
        if on is not None:
            config_mod.set_session_muted("jmo", not on)
        voice = not roomvoice._muted("jmo", config_mod.load_raw_config())
        return {"room": room, "on": voice, "audible": voice, "reasons": [], "sessions": ["jmo"]}

    fake = FakeHoldState()
    b = Bridge(log_fn=lambda _: None, read_playback_state=fake.read, clear_current_message=fake.clear,
               set_paused=fake.set_paused, set_let_through=fake.set_let_through, room_voice=room_voice)
    assert b.start({"bind": "127.0.0.1", "port": 0, "allowed_origins": ["https://ok.example"]})
    try:
        call(b, "POST", "/pause", {"let": ["jmo"]})
        page_rev = _rev(b)
        assert install_mod.toggle_global_mute() is True
        status, body, _ = call(b, "POST", "/pause", {"let": ["jmo"], "let_rev": page_rev})
        assert status == 409 and body["let_rev"] != page_rev
        assert "muted" not in config_mod.session_read("jmo"), "no flag was written over the global mute"
        assert room_voice("jmo", None)["on"] is False  # type: ignore[index]
    finally:
        b.stop()


def test_a_stale_let_after_a_sandboxs_mute_is_409_and_the_room_stays_muted(
    tts_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """codex-tts, 12-05 (79dc): a sandbox's mute reaches the daemon as a queued op, then the page's old POST comes.

    The mute is applied by the daemon's authority (mutes.py), so it moves the revision as any
    mute on the Mac does, and the stale list neither lets the room through nor turns it on.
    """
    from claude_code_tts import mutes, roomvoice

    (tts_home / "sessions.d").mkdir()
    config_mod.session_file("jmo").write_text(json.dumps({"persona": "claude-connery"}))
    real_host = mutes.HOST_FILE.read_text()

    def room_voice(room: str, on: bool | None) -> dict | None:
        if room != "jmo":
            return None
        voice = not roomvoice._muted("jmo", config_mod.load_raw_config())
        return {"room": room, "on": voice, "audible": voice, "reasons": [], "sessions": ["jmo"]}

    fake = FakeHoldState()
    b = Bridge(log_fn=lambda _: None, read_playback_state=fake.read, clear_current_message=fake.clear,
               set_paused=fake.set_paused, set_let_through=fake.set_let_through, room_voice=room_voice)
    assert b.start({"bind": "127.0.0.1", "port": 0, "allowed_origins": ["https://ok.example"]})
    try:
        call(b, "POST", "/pause", {"let": ["jmo"]})
        page_rev = _rev(b)
        host, _, _ = mutes.host_id().partition("|")
        mutes.HOST_FILE.write_text(json.dumps({"host_id": f"{host}|a-sandbox-boot"}))  # the sandbox's view
        queued = mutes.run({"op": "session", "sessions": ["jmo"], "muted": True}, wait_s=0)
        assert queued["queued"] and roomvoice._muted("jmo", {}) is False
        mutes.HOST_FILE.write_text(real_host)
        assert mutes.apply_queued()[0]["ok"]  # the daemon's next pass
        status, body, _ = call(b, "POST", "/pause", {"let": ["jmo"], "let_rev": page_rev})
        assert status == 409 and body["let_rev"] != page_rev
        assert roomvoice._muted("jmo", {}) is True
    finally:
        b.stop()


def test_let_rev_names_the_hold_its_rooms_and_the_mutes_not_their_order() -> None:
    held = {"paused": True, "paused_by": "user", "paused_since": 100.0, "let_through": ["a", "b"]}
    assert let_rev(held) == let_rev({**held, "let_through": ["b", "a"]})
    assert let_rev(held) != let_rev({**held, "let_through": ["a"]})
    assert let_rev(held) != let_rev({**held, "paused_since": 200.0}), "a new hold is a new list"
    assert let_rev({"paused": True, "paused_by": "mic", "let_through": ["a"]}) == let_rev({})
    marks = [["x", False], ["y", True]]
    assert let_rev(held, marks) == let_rev(held, list(reversed(marks)))
    assert let_rev(held, marks) != let_rev(held, [["x", True], ["y", True]]), "any mute moves it"


def test_let_rev_that_is_not_a_string_is_400(held_voice_server: Bridge) -> None:
    assert call(held_voice_server, "POST", "/pause", {"let": ["tts"], "let_rev": 7})[0] == 400


def test_pause_let_with_its_rev_turns_on_the_voice_of_a_muted_room(held_voice_server: Bridge) -> None:
    """JMO, 2026-12-02: hear's box let a room through while a session mute kept it silent."""
    rooms = held_voice_server.rooms  # type: ignore[attr-defined]
    status, body, _ = call(held_voice_server, "POST", "/pause",
                           {"let": ["jmo", "tts", "browser"], "let_rev": _rev(held_voice_server)})
    assert status == 200 and body["let_through"] == ["jmo", "tts", "browser"]
    assert body["voice_on"] == ["jmo"], "only the muted room; a name with no switch is passed over"
    assert rooms == {"jmo": True, "tts": True}
    assert any("Bridge turned on the voice of jmo" in ln for ln in held_voice_server.logs)  # type: ignore[attr-defined]
    status, body, _ = call(held_voice_server, "POST", "/pause", {"let": [], "let_rev": body["let_rev"]})
    assert body["voice_on"] == [] and rooms["jmo"] is True, "leaving the list never mutes"


def test_voice_reads_and_sets_the_one_switch(voice_server: Bridge) -> None:
    status, body, _ = call(voice_server, "GET", "/voice?room=jmo")
    assert status == 200 and body["on"] is False
    status, body, _ = call(voice_server, "POST", "/voice", {"room": "jmo", "on": True})
    assert status == 200 and body["on"] is True and body["audible"] is True
    assert call(voice_server, "GET", "/voice?room=jmo")[1]["on"] is True, "read back, not a copy"
    assert voice_server.calls == [("jmo", None), ("jmo", True), ("jmo", None)]  # type: ignore[attr-defined]
    assert any("Bridge turned room jmo on" in ln for ln in voice_server.logs)  # type: ignore[attr-defined]
    assert not [ln for ln in voice_server.logs if ln.startswith("http GET /voice")]  # type: ignore[attr-defined]


@pytest.mark.parametrize("method, path, body, code", [
    ("GET", "/voice?room=nope", None, 404),
    ("POST", "/voice", {"room": "nope", "on": True}, 404),
    ("GET", "/voice", None, 400),
    ("GET", "/voice?room=a%20b", None, 400),
    ("POST", "/voice", {"room": "jmo"}, 400),
    ("POST", "/voice", {"room": "jmo", "on": "yes"}, 400),
    ("POST", "/voice", {"on": True}, 400),
])
def test_voice_refuses_what_it_cannot_do(voice_server: Bridge, method: str, path: str, body: dict | None,
                                         code: int) -> None:
    assert call(voice_server, method, path, body)[0] == code


def test_voice_needs_the_token(voice_server: Bridge) -> None:
    assert call(voice_server, "GET", "/voice?room=jmo", token=None)[0] == 401
    assert call(voice_server, "POST", "/voice", {"room": "jmo", "on": True}, token=None)[0] == 401
    assert voice_server.calls == []  # type: ignore[attr-defined]


def test_voice_on_a_daemon_with_no_switch_is_501(server: Bridge) -> None:
    assert call(server, "GET", "/voice?room=jmo")[0] == 501
    assert call(server, "POST", "/voice", {"room": "jmo", "on": True})[0] == 501
