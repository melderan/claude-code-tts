"""`claude-tts summon`: one room calls the person through their hold, louder, and learns if it landed.

JMO, 2026-11-07: "If you need GPG you should unmute, increase volume, and say loudly the 5 magic
words 'JMO I need your help!'" Haley asked for one call that does it for one room only: through
the person's hold without letting anyone else through, the output volume raised and put back,
spoken next, and a ledger row saying played or failed. Never through a call.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

import claude_code_tts.daemon as d
import claude_code_tts.state as st
from claude_code_tts import ledger, volume
from claude_code_tts.bridge import JOBS
from claude_code_tts.state import hold, may_play
from tests import loop_passes

ROOM = "carol--claude--summoner"


# --- the volume, raised and put back -------------------------------------------------------


class FakeMac:
    """osascript's volume, as a runner volume.py can call."""

    def __init__(self, level: int | None = 30, muted: bool = False, refuse_set: bool = False) -> None:
        self.level, self.muted, self.refuse_set = level, muted, refuse_set
        self.sets: list[tuple[int, bool]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        script = argv[-1]
        if script == "get volume settings":
            shown = "missing value" if self.level is None else str(self.level)
            out = f"output volume:{shown}, input volume:58, alert volume:100, output muted:{str(self.muted).lower()}"
            return subprocess.CompletedProcess(argv, 0, out, "")
        if self.refuse_set:
            return subprocess.CompletedProcess(argv, 1, "", "no")
        # osascript -e "set volume output volume N" -e "set volume with|without output muted"
        assert argv[0] == volume.OSASCRIPT and argv[1] == "-e" and argv[3] == "-e", argv
        level_words, mute_words = argv[2].split(), argv[4].split()
        assert level_words[:4] == ["set", "volume", "output", "volume"] and mute_words[3:] == ["output", "muted"]
        self.level, self.muted = int(level_words[4]), mute_words[2] == "with"
        self.sets.append((self.level, self.muted))
        return subprocess.CompletedProcess(argv, 0, "", "")


def _logs() -> tuple[list[str], object]:
    lines: list[str] = []
    return lines, lambda msg, level="INFO": lines.append(f"{level} {msg}")


def test_parse_settings() -> None:
    assert volume.parse_settings("output volume:44, input volume:58, alert volume:100, output muted:false") == (
        volume.Output(44, False)
    )
    assert volume.parse_settings("output volume:7, input volume:1, alert volume:1, output muted:true") == (
        volume.Output(7, True)
    )
    assert volume.parse_settings("output volume:missing value, input volume:58, alert volume:100, output muted:false") is None


def test_a_summon_raises_the_volume_and_puts_it_back(tmp_path: Path) -> None:
    mac, (_, log) = FakeMac(level=30, muted=True), _logs()
    restore = tmp_path / "volume-restore.json"
    with volume.raised(80, log, run=mac, platform="darwin", path=restore):
        assert (mac.level, mac.muted) == (80, False)
        assert json.loads(restore.read_text()) == {"volume": 30, "muted": True}, "no record for a crash to restore"
    assert (mac.level, mac.muted) == (30, True)
    assert mac.sets == [(80, False), (30, True)]
    assert not restore.exists()


def test_the_volume_is_put_back_when_the_play_raises(tmp_path: Path) -> None:
    mac, (_, log) = FakeMac(level=20), _logs()
    with pytest.raises(RuntimeError), volume.raised(80, log, run=mac, platform="darwin", path=tmp_path / "r.json"):
        raise RuntimeError("player died")
    assert mac.level == 20


def test_a_summon_never_turns_anyone_down(tmp_path: Path) -> None:
    mac, (_, log) = FakeMac(level=95), _logs()
    with volume.raised(80, log, run=mac, platform="darwin", path=tmp_path / "r.json"):
        pass
    assert mac.sets == []


def test_an_ordinary_message_and_another_platform_touch_nothing(tmp_path: Path) -> None:
    mac, (lines, log) = FakeMac(level=10), _logs()
    with volume.raised(None, log, run=mac, platform="darwin", path=tmp_path / "r.json"):
        pass
    with volume.raised(80, log, run=mac, platform="linux", path=tmp_path / "r.json"):
        pass
    assert mac.sets == []
    assert any("not on macOS" in line for line in lines)


def test_an_unreadable_volume_is_left_alone(tmp_path: Path) -> None:
    mac, (lines, log) = FakeMac(level=None), _logs()
    with volume.raised(80, log, run=mac, platform="darwin", path=tmp_path / "r.json"):
        pass
    assert mac.sets == []
    assert any("cannot be read" in line for line in lines)


def test_a_refused_raise_leaves_no_record(tmp_path: Path) -> None:
    mac, (_, log) = FakeMac(level=10, refuse_set=True), _logs()
    restore = tmp_path / "r.json"
    with volume.raised(80, log, run=mac, platform="darwin", path=restore):
        pass
    assert not restore.exists()


def test_a_daemon_that_died_mid_summon_is_undone_at_the_next_start(tmp_path: Path) -> None:
    mac, (_, log) = FakeMac(level=80), _logs()
    restore = tmp_path / "volume-restore.json"
    restore.write_text(json.dumps({"volume": 25, "muted": True}))
    assert volume.restore_left_over(log, run=mac, path=restore)
    assert (mac.level, mac.muted) == (25, True)
    assert not restore.exists()
    assert not volume.restore_left_over(log, run=mac, path=restore), "nothing left over is no work"


def test_clamp() -> None:
    assert volume.clamp(80) == 80
    assert volume.clamp(500) == 100
    assert volume.clamp(0) == 1
    assert volume.clamp(None) is None
    assert volume.clamp(True) is None
    assert volume.clamp("80") is None


# --- who may play ------------------------------------------------------------------------------


class TestMayPlay:
    held = {"paused": True, "paused_by": "user", "paused_since": 100.0, "let_through": ["bob--claude--b"]}

    def test_through_a_persons_hold_set_before_it(self) -> None:
        assert may_play(self.held, ROOM, "now", 101.0, summon=True)

    def test_a_hold_set_after_it_holds_it(self) -> None:
        assert not may_play(self.held, ROOM, "now", 99.0, summon=True)

    def test_a_recording_holds_it(self) -> None:
        assert not may_play({**self.held, "paused_by": "mic"}, ROOM, "now", 101.0, summon=True)
        assert not may_play({**self.held, "mic_held": True}, ROOM, "now", 101.0, summon=True)

    def test_never_through_a_call(self) -> None:
        call = {"paused": False, "meeting": {"apps": ["zoom.us"], "since": 100.0}}
        assert not may_play(call, ROOM, "now", 101.0, summon=True)
        assert may_play(call, "browser", "now", 101.0), "a click after the call began is still the person's"

    def test_the_room_itself_stays_held(self) -> None:
        assert not may_play(self.held, ROOM, "", 101.0)


# --- the command -------------------------------------------------------------------------------


def _summon_args(*words: str, volume_level: int = 80, wait: float = 0.0) -> argparse.Namespace:
    return argparse.Namespace(text=list(words), volume=volume_level, wait=wait)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_TTS_SESSION", ROOM)
    return tmp_path


def _run_summon(args: argparse.Namespace, queue_dir: Path) -> int:
    from claude_code_tts import cli, msgqueue

    with (
        patch.object(msgqueue, "QUEUE_DIR", queue_dir),
        patch("claude_code_tts.audio.daemon_healthy", return_value=True),
        patch.object(cli, "get_session_id", return_value=ROOM),
    ):
        try:
            cli.cmd_summon(args)
        except SystemExit as e:
            return int(e.code or 0)
    return 0


def test_summon_queues_one_now_block_in_the_rooms_voice_with_a_ledger_row(home: Path) -> None:
    queue_dir = home / "queue"
    # --wait 0: queued and not waited for is exit 1; only a played outcome is 0 (Haley fa7b, 9.91.0).
    assert _run_summon(_summon_args("JMO", "I", "need", "your", "help!"), queue_dir) == 1
    (f,) = list(queue_dir.glob("*.json"))
    msg = json.loads(f.read_text())
    assert msg["text"] == "JMO I need your help!"
    assert (msg["lane"], msg["source"], msg["summon"], msg["volume"]) == ("now", "summon", True, 80)
    assert msg["session_id"] == ROOM
    (row,) = ledger.read(ROOM)
    assert (row["id"], row["event"], row["text"]) == (msg["id"], "summon", "JMO I need your help!")


def test_summon_changes_neither_the_hold_nor_the_mute(home: Path) -> None:
    state_file = home / ".claude-tts" / "playback.json"
    with patch.object(st, "PLAYBACK_STATE_FILE", state_file):
        hold(["bob--claude--b"])
        before = st.read_playback_state()
        assert _run_summon(_summon_args("help"), home / "queue") == 1  # queued, not waited for
        after = st.read_playback_state()
    assert {k: after.get(k) for k in ("paused", "paused_by", "let_through")} == {
        k: before.get(k) for k in ("paused", "paused_by", "let_through")
    }


@pytest.mark.parametrize(("outcome", "code"), [("played", 0), ("dropped", 1), ("failed", 1)])
def test_summon_exits_on_the_daemons_outcome(home: Path, outcome: str, code: int) -> None:
    with patch.object(ledger, "new_id", return_value="feedfacecafe0001"):
        ledger.record_outcome(ROOM, "feedfacecafe0001", outcome, "" if outcome == "played" else "age")
        assert _run_summon(_summon_args("help", wait=5.0), home / "queue") == code


def test_queued_not_waited_for_says_so_on_stderr(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_summon(_summon_args("help"), home / "queue") == 1
    assert "queued, not waited for" in capsys.readouterr().err


def test_a_failed_outcome_gives_its_reason_on_stderr(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with patch.object(ledger, "new_id", return_value="feedfacecafe0002"):
        ledger.record_outcome(ROOM, "feedfacecafe0002", "dropped", "summon not allowed from this room")
        assert _run_summon(_summon_args("help", wait=5.0), home / "queue") == 1
    assert "summon not allowed from this room" in capsys.readouterr().err


# --- who may summon (config summon_from; Haley fa7b: the jmo room only, unless JMO says otherwise) ---


@pytest.mark.parametrize(("summon_from", "allowed"), [
    (None, True), ([], True), ("carol", True),  # missing, empty or not a list: any room, as before 9.91.0
    (["summoner"], True), ([ROOM], True), (["bob--claude--b"], False),
])
def test_summon_allowed(summon_from: object, allowed: bool) -> None:
    assert st.summon_allowed(ROOM, summon_from) is allowed


def test_a_room_summon_from_does_not_list_is_refused_and_queues_nothing(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from claude_code_tts import cli

    with patch.object(cli, "load_raw_config", return_value={"summon_from": ["bob--claude--b"]}):
        assert _run_summon(_summon_args("help", wait=5.0), home / "queue") == 1
    assert "summon_from does not list" in capsys.readouterr().err
    assert not (home / "queue").exists() or not list((home / "queue").glob("*.json"))
    assert ledger.read(ROOM) == [], "a refused summon writes no ledger row: nothing was accepted"


def test_the_daemon_drops_a_summon_from_a_room_not_listed_and_keeps_the_rest(home: Path) -> None:
    """A queue file written around the CLI (an older CLI, a hand) is refused where every pass reads the queue."""
    from claude_code_tts import msgqueue

    queue_dir = home / "queue"
    with (
        patch.object(msgqueue, "QUEUE_DIR", queue_dir),
        patch.object(d, "load_raw_config", return_value={"summon_from": ["bob--claude--b"]}),
    ):
        refused, _ = msgqueue.write_message(
            {"session_id": ROOM, "project": "s", "text": "help", "lane": "now", "source": "summon", "summon": True}
        )
        listed, _ = msgqueue.write_message(
            {"session_id": "bob--claude--b", "project": "b", "text": "help", "lane": "now", "source": "summon",
             "summon": True}
        )
        plain, _ = msgqueue.write_message({"session_id": ROOM, "project": "s", "text": "an ordinary reply"})
        kept = d.get_queue_messages()
    assert {m["_file"] for m in kept} == {listed, plain}
    assert not refused.exists() and listed.exists() and plain.exists()
    (out,) = ledger.outcomes(ROOM)
    assert (out["outcome"], out["reason"]) == ("dropped", "summon not allowed from this room")


def test_a_summon_plays_through_a_plain_pause_and_the_other_rooms_stay_held(home: Path) -> None:
    """Haley fa7b item 3: `claude-tts pause` (no let list), then a summon. On 11-14 the Mac ran
    9.86.2, older than summon, and the call sat behind the pause for six hours."""
    with patch.object(st, "PLAYBACK_STATE_FILE", home / "playback.json"):
        st.set_paused(True)
        state = st.read_playback_state()
    after = float(state["paused_since"]) + 1
    assert may_play(state, ROOM, "now", after, summon=True)
    assert not may_play(state, "bob--claude--b", "", after), "another room's speech stays held"
    assert not may_play(state, ROOM, "", after), "the summoning room's ordinary speech stays held"


def test_a_mac_muted_with_mute_all_still_queues_a_summon(home: Path) -> None:
    # 2026-11-29: a Mac that should stay silent but still answer to a summon is
    # `claude-tts mute --all`; a muted room's hooks queue nothing, its summon still goes.
    from claude_code_tts import cli
    from claude_code_tts import config as config_mod

    tts = home / ".claude-tts"
    (tts / "sessions.d").mkdir(parents=True)
    (tts / "config.json").write_text(json.dumps({"mode": "queue"}))
    (tts / "sessions.d" / f"{ROOM}.json").write_text(json.dumps({"muted": False}))
    with (
        patch.object(config_mod, "TTS_CONFIG_DIR", tts),
        patch.object(config_mod, "TTS_CONFIG_FILE", tts / "config.json"),
        patch.object(config_mod, "TTS_SESSIONS_DIR", tts / "sessions.d"),
        patch.object(cli, "TTS_CONFIG_FILE", tts / "config.json"),
        patch.object(cli, "TTS_SESSIONS_DIR", tts / "sessions.d"),
    ):
        cli.cmd_mute(argparse.Namespace(all=True, room=None, here=False, session=None))
        assert config_mod.load_config(ROOM).muted  # the room's own hooks would speak nothing
        assert _run_summon(_summon_args("JMO", "I", "need", "your", "help!"), home / "queue") == 1
    (f,) = list((home / "queue").glob("*.json"))
    msg = json.loads(f.read_text())
    assert (msg["session_id"], msg["summon"], msg["text"]) == (ROOM, True, "JMO I need your help!")


def test_summon_without_an_outcome_times_out_with_exit_1(home: Path) -> None:
    assert _run_summon(_summon_args("help", wait=0.3), home / "queue") == 1


@pytest.mark.parametrize("bad", [0, 101])
def test_a_volume_out_of_range_is_a_usage_error(home: Path, bad: int) -> None:
    assert _run_summon(_summon_args("help", volume_level=bad), home / "queue") == 2


def test_no_daemon_is_exit_1_and_nothing_queued(home: Path) -> None:
    from claude_code_tts import cli, msgqueue

    with (
        patch.object(msgqueue, "QUEUE_DIR", home / "queue"),
        patch("claude_code_tts.audio.daemon_healthy", return_value=False),
        patch.object(cli, "get_session_id", return_value=ROOM),
        pytest.raises(SystemExit) as e,
    ):
        cli.cmd_summon(_summon_args("help"))
    assert e.value.code == 1
    assert not list((home / "queue").glob("*.json")) if (home / "queue").exists() else True


# --- --no-wait: a caller whose job ends at the queue (a hub's tap, 9.96.0) --------------------


def _run_main(argv: list[str], queue_dir: Path, *, healthy: bool = True, raw: dict | None = None) -> int:
    """The summon through the real parser, as a caller with no shell execs it."""
    from claude_code_tts import cli, msgqueue

    with (
        patch.object(msgqueue, "QUEUE_DIR", queue_dir),
        patch("claude_code_tts.audio.daemon_healthy", return_value=healthy),
        patch.object(cli, "get_session_id", return_value=ROOM),
        patch.object(cli, "load_raw_config", return_value=raw or {}),
        pytest.raises(SystemExit) as e,
    ):
        cli.main(argv)
    return int(e.value.code or 0)


def test_no_wait_queues_and_exits_0_with_a_text_that_begins_with_a_dash(home: Path) -> None:
    assert _run_main(["summon", "--no-wait", "--", "-n JMO, the gpg bridge is cold"], home / "queue") == 0
    (f,) = list((home / "queue").glob("*.json"))
    msg = json.loads(f.read_text())
    assert (msg["text"], msg["summon"], msg["session_id"]) == ("-n JMO, the gpg bridge is cold", True, ROOM)
    (row,) = ledger.read(ROOM)
    assert row["id"] == msg["id"]


def test_no_wait_still_exits_1_when_refused_or_no_daemon(home: Path) -> None:
    refused = {"summon_from": ["bob--claude--b"]}
    assert _run_main(["summon", "--no-wait", "--", "help"], home / "queue", raw=refused) == 1
    assert _run_main(["summon", "--no-wait", "--", "help"], home / "queue", healthy=False) == 1
    assert not (home / "queue").exists() or not list((home / "queue").glob("*.json"))


def test_no_wait_with_wait_is_a_usage_error(home: Path) -> None:
    assert _run_main(["summon", "--no-wait", "--wait", "5", "--", "help"], home / "queue") == 2


def test_wait_0_keeps_its_exit_1(home: Path) -> None:
    assert _run_main(["summon", "--wait", "0", "--", "help"], home / "queue") == 1


# --- the daemon --------------------------------------------------------------------------------


def _harness():
    import importlib.util

    spec = importlib.util.spec_from_file_location("test_pause_ledger", Path(__file__).parent / "test_pause_ledger.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod.loop_harness, mod.stop_loop


def _wait_for(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


@pytest.mark.parametrize("unit", ["message", "sentence"])
def test_the_daemon_plays_a_summon_through_a_hold_loud_and_writes_played(
    home: Path, monkeypatch: pytest.MonkeyPatch, unit: str
) -> None:
    loop_harness, stop_loop = _harness()
    state_dir, queue_dir, spoken, patches = loop_harness(home, {"speech_unit": unit})
    raised_with: list[object] = []

    @contextmanager
    def recording_raise(level: object, log: object) -> Iterator[None]:
        raised_with.append(level)
        yield

    patches.append(patch.object(d.volume, "raised", recording_raise))
    for p in patches:
        p.start()
    JOBS._jobs.clear()
    JOBS._cancel.clear()
    st.write_playback_state(paused=False, paused_by=None, audio_pid=None, current_message=None)

    def run() -> None:
        d._shutdown_requested = False
        d._daemon_mode = True
        d.daemon_loop()

    runner = threading.Thread(target=run, daemon=True)
    runner.start()
    try:
        assert _wait_for(lambda: (state_dir / "daemon.heartbeat").exists()), "loop never reached its idle pass"
        hold([])
        time.sleep(0.05)  # sleep-ok: the summon must be queued after the hold began, by the clock
        from claude_code_tts import msgqueue

        msgqueue.write_message({"session_id": "alice--claude--a", "project": "a", "text": "a held room"})
        with patch("claude_code_tts.audio.daemon_healthy", return_value=True):
            from claude_code_tts import cli

            with patch.object(cli, "get_session_id", return_value=ROOM), pytest.raises(SystemExit):
                cli.cmd_summon(_summon_args("JMO I need your help!"))  # --wait 0: queued, exit 1
        assert _wait_for(lambda: "JMO I need your help!" in spoken), "the summon never played through the hold"
        assert _wait_for(
            lambda: any(o.get("outcome") == "played" for o in ledger.outcomes(ROOM))
        ), "no played row in the room's ledger"
        assert loop_passes.wait_passes(3), "the loop stopped passing"
        assert spoken == ["JMO I need your help!"], "another room spoke through the hold"
        assert raised_with and set(raised_with) == {80}
        assert st.read_playback_state()["paused"] is True, "the summon released the hold"
        (row,) = ledger.read(ROOM)
        assert row["outcome"] == "played"
    finally:
        stop_loop(runner)
        for p in reversed(patches):
            p.stop()


def test_the_pause_hotkey_during_a_summon_stops_only_that_read(home: Path) -> None:
    """The person silences the call with the key they know; the hold stays and nobody else floods in."""
    from claude_code_tts import cli, msgqueue
    from tests.test_now_lane import _pause_hotkey, _run_loop

    playing = home / "summon-playing"
    body = f'case "$*" in *summoner*) echo x >> {playing}; sleep 2 ;; *) sleep 0.05 ;; esac'
    state_dir, queue_dir, spoken, stop = _run_loop(home, body)
    try:
        hold([])
        time.sleep(0.05)  # sleep-ok: the summon must be queued after the hold began, by the clock
        msgqueue.write_message({"session_id": "alice--claude--a", "project": "a", "text": "a room waits"})
        with (
            patch("claude_code_tts.audio.daemon_healthy", return_value=True),
            patch.object(cli, "get_session_id", return_value=ROOM),
            pytest.raises(SystemExit),
        ):
            cli.cmd_summon(_summon_args("JMO I need your help!"))  # --wait 0: queued, exit 1
        assert _wait_for(lambda: playing.exists()), "the summon never started"
        _pause_hotkey()
        assert _wait_for(
            lambda: any(o.get("outcome") == "cancelled" for o in ledger.outcomes(ROOM))
        ), "the hotkey did not stop the summon"
        assert loop_passes.wait_passes(3), "the loop stopped passing"
        state = st.read_playback_state()
        assert state["paused"] is True and state["paused_by"] == "user", "the hold stays"
        assert spoken == ["JMO I need your help!"], "the room waits and the summon does not resume"
    finally:
        stop()


# --- the summon's sound (JMO 2026-11-29: "a peaceful kind of chime or humm") -------------------


@pytest.mark.parametrize(
    ("asked", "configured", "name", "noted"),
    [
        (None, None, "chime", False),
        (None, "hum", "hum", False),
        ("none", "hum", "none", False),
        ("hum", "none", "hum", False),
        (" Hum ", None, "hum", False),
        ("gong", "hum", "hum", True),
        (None, "gong", "chime", True),
        ("", "", "chime", False),
    ],
)
def test_the_message_then_the_config_then_chime_choose_the_sound(
    asked: object, configured: object, name: str, noted: bool
) -> None:
    from claude_code_tts import summonsound

    got, note = summonsound.choose(asked, configured)
    assert got == name
    assert bool(note) == noted
    if noted:
        assert "gong" in note, "the note names the word that was passed over"


@pytest.mark.parametrize("name", ["chime", "hum"])
def test_each_sound_is_soft_ends_at_zero_and_is_a_real_wav(tmp_path: Path, name: str) -> None:
    import wave

    from claude_code_tts import summonsound

    data = summonsound.samples(name)
    assert len(data) == int(summonsound.RATE * summonsound.LENGTHS[name])
    assert max(abs(x) for x in data) == pytest.approx(summonsound.PEAK, rel=0.02), "normalized to PEAK"
    assert abs(data[-1]) < 1e-6, "the last sample is silence, so the player ends on no click"
    path = tmp_path / f"{name}.wav"
    assert summonsound.write_wav(name, path)
    with wave.open(str(path), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, summonsound.RATE)
        assert w.getnframes() == len(data)


def test_the_chime_and_the_hum_differ_and_none_writes_nothing(tmp_path: Path) -> None:
    from claude_code_tts import summonsound

    assert summonsound.samples("chime")[:2000] != summonsound.samples("hum")[:2000]
    assert summonsound.samples("none") == []
    assert summonsound.write_wav("none", tmp_path / "none.wav") is False
    assert not (tmp_path / "none.wav").exists()


@pytest.mark.parametrize("sound", [None, "hum"])
def test_summon_sound_rides_on_the_message_and_the_ledger_only_when_asked(home: Path, sound: str | None) -> None:
    args = _summon_args("JMO", "I", "need", "your", "help!")
    args.sound = sound
    _run_summon(args, home / "queue")
    (f,) = list((home / "queue").glob("*.json"))
    msg = json.loads(f.read_text())
    (row,) = ledger.read(ROOM)
    if sound is None:
        assert "summon_sound" not in msg and "sound" not in row, "the playing machine's config decides"
    else:
        assert msg["summon_sound"] == row["sound"] == "hum"


def test_sound_takes_only_a_known_name() -> None:
    from claude_code_tts import cli

    with patch.object(cli.sys, "argv", ["claude-tts", "summon", "--sound", "gong", "help"]), pytest.raises(
        SystemExit
    ) as e:
        cli.main()
    assert e.value.code == 2


def _player_log_body(log: Path, slow: str = "") -> str:
    """A fake player that writes each file it plays to log, sleeping 2 s on a file matching slow.

    A slow file played to its end adds a "finished" line; one the daemon cut off never does.
    """
    slow_case = f'*{slow}*) sleep 2; echo "finished $*" >> {log} ;; ' if slow else ""
    return f'echo "$*" >> {log}; case "$*" in {slow_case}*) sleep 0.05 ;; esac'


def _summon_through_a_hold(*words: str, sound: str | None = None) -> None:
    from claude_code_tts import cli

    hold([])
    time.sleep(0.05)  # sleep-ok: the summon must be queued after the hold began, by the clock
    args = _summon_args(*words)
    args.sound = sound
    with (
        patch("claude_code_tts.audio.daemon_healthy", return_value=True),
        patch.object(cli, "get_session_id", return_value=ROOM),
        pytest.raises(SystemExit),
    ):
        cli.cmd_summon(args)  # --wait 0: queued, exit 1


def _played(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize("unit", ["message", "sentence"])
@pytest.mark.parametrize(
    ("configured", "asked", "first"),
    [({}, None, "tts_summon_chime_"), ({"summon_sound": "hum"}, None, "tts_summon_hum_"),
     ({"summon_sound": "hum"}, "chime", "tts_summon_chime_")],
)
def test_the_sound_plays_first_through_a_hold_then_the_words(
    home: Path, unit: str, configured: dict, asked: str | None, first: str
) -> None:
    from tests.test_now_lane import _run_loop

    log = home / "played.log"
    _, _, spoken, stop = _run_loop(home, _player_log_body(log), {"speech_unit": unit, **configured})
    try:
        _summon_through_a_hold("JMO I need your help!", sound=asked)
        assert _wait_for(
            lambda: any(o.get("outcome") == "played" for o in ledger.outcomes(ROOM))
        ), "the summon never played"
        played = _played(log)
        assert len(played) >= 2, played
        assert first in played[0], f"the sound did not open the summon: {played}"
        assert all("tts_summon_" not in p for p in played[1:]), f"the sound played twice: {played}"
        assert not list(d.AUDIO_TMP_DIR.glob("tts_summon_*.wav")), "the sound's WAV was left behind"
        assert spoken == ["JMO I need your help!"]
    finally:
        stop()


def test_summon_sound_none_plays_only_the_words(home: Path) -> None:
    from tests.test_now_lane import _run_loop

    log = home / "played.log"
    _, _, _, stop = _run_loop(home, _player_log_body(log), {"summon_sound": "none"})
    try:
        _summon_through_a_hold("JMO I need your help!")
        assert _wait_for(lambda: any(o.get("outcome") == "played" for o in ledger.outcomes(ROOM)))
        played = _played(log)
        assert played and all("tts_summon_" not in p for p in played), played
    finally:
        stop()


def test_an_ordinary_message_plays_no_summon_sound(home: Path) -> None:
    from claude_code_tts import msgqueue
    from tests.test_now_lane import _run_loop

    log = home / "played.log"
    _, _, spoken, stop = _run_loop(home, _player_log_body(log))
    try:
        msgqueue.write_message({"session_id": "alice--claude--a", "project": "a", "text": "plain words"})
        assert _wait_for(lambda: spoken == ["plain words"] and len(_played(log)) >= 1)
        assert loop_passes.wait_passes(3), "the loop stopped passing"
        assert all("tts_summon_" not in p for p in _played(log)), _played(log)
    finally:
        stop()


def test_the_pause_hotkey_during_the_sound_stops_the_words_too(home: Path) -> None:
    """The person who silences the chime has heard the call; the words must not follow it."""
    from tests.test_now_lane import _pause_hotkey, _run_loop

    log = home / "played.log"
    _, _, _, stop = _run_loop(home, _player_log_body(log, slow="tts_summon_"))
    try:
        _summon_through_a_hold("JMO I need your help!")
        assert _wait_for(lambda: any("tts_summon_" in p for p in _played(log))), "the sound never started"
        _pause_hotkey()
        assert _wait_for(
            lambda: any(o.get("outcome") == "cancelled" for o in ledger.outcomes(ROOM))
        ), "the hotkey did not stop the summon"
        assert loop_passes.wait_passes(3), "the loop stopped passing"
        assert all("summoner" not in p for p in _played(log)), f"the words played after the hotkey: {_played(log)}"
        assert not any(p.startswith("finished") for p in _played(log)), "the hotkey did not cut the sound off"
        state = st.read_playback_state()
        assert state["paused"] is True and state["paused_by"] == "user", "the hold stays"
    finally:
        stop()
