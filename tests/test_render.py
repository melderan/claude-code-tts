"""`claude-tts render`: a room's words from a file as a clip the daemon makes and never plays.

Asked by the jmo room on 2026-12-03 (c4a6): a friend's write-up goes to Slack with the audio
Claude TTS made for it, so the clip must exist as a file in the room's own voice, and the clips
are bounded from day one (primal-coin-no-unbounded-storage-growth).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import threading
import time
import wave
from pathlib import Path
from unittest.mock import patch

import pytest

import claude_code_tts.daemon as d
from claude_code_tts import ledger, render

ROOM = "carol--claude--writer"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_TTS_SESSION", ROOM)
    return tmp_path


def _wav(path: Path, seconds: float = 0.5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x01" * int(16000 * seconds))


def _job(render_id: str = "outbox-1", text: str = "Shipped the render command today.", **extra: object) -> dict:
    return {"session_id": ROOM, "project": "writer", "persona": "claude-prime", "speed": 1.8,
            "speed_method": "playback", "text": text, "id": render_id, "ledger_id": "led1",
            "timestamp": time.time(), **extra}


def _synth_ok(text: str, persona: str, path: Path, *a: object, **kw: object) -> bool:
    _wav(path)
    return True


# --- ids and paths -------------------------------------------------------------------------


@pytest.mark.parametrize("good", ["a", "20261203T020707Z-jmo-c4a6", "x.y_z-1"])
def test_an_id_is_a_file_name(good: str) -> None:
    assert render.valid_id(good)


@pytest.mark.parametrize("bad", ["", ".hidden", "../up", "a/b", "a..b", "x" * 129, "sp ace"])
def test_an_id_that_could_leave_its_directory_is_refused(bad: str) -> None:
    assert not render.valid_id(bad)


def test_a_room_named_queue_never_lands_in_the_job_directory() -> None:
    assert render.room_dir_name("queue") != render.QUEUE
    assert render.room_dir_name("a/b") == "a_b"


def test_a_torn_job_is_not_a_job(home: Path) -> None:
    render.queue_dir().mkdir(parents=True)
    (render.queue_dir() / "1.0-x.json").write_text("{not json")
    (render.queue_dir() / "2.0-y.json").write_text(json.dumps({**_job(), "id": "../escape"}))
    assert [render.read_job(p) for p in render.pending_jobs()] == [None, None]


def test_jobs_are_taken_oldest_first_and_a_temp_file_is_not_one(home: Path) -> None:
    first = render.write_job(_job("first"))
    second = render.write_job(_job("second"))
    (render.queue_dir() / ".partial.json").write_text("{}")
    assert render.pending_jobs() == [first, second]


# --- convert -------------------------------------------------------------------------------


def test_without_afconvert_the_clip_is_the_wav(home: Path) -> None:
    wav = home / "in.wav"
    _wav(wav)
    with patch.object(render.shutil, "which", return_value=None):
        clip = render.convert(wav, home / "out" / "c1")
    assert clip == home / "out" / "c1.wav" and clip.read_bytes() == wav.read_bytes()
    assert sorted(p.name for p in (home / "out").iterdir()) == ["c1.wav"]


def test_afconvert_makes_mono_aac_at_64_kbit_and_the_old_wav_of_that_id_goes(home: Path) -> None:
    wav = home / "in.wav"
    _wav(wav)
    _wav(home / "out" / "c1.wav")  # an earlier render of the same id, made where afconvert was missing
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        shutil.copyfile(argv[-2], argv[-1])
        return subprocess.CompletedProcess(argv, 0, "", "")

    with patch.object(render.shutil, "which", return_value="/usr/bin/afconvert"):
        clip = render.convert(wav, home / "out" / "c1", run=fake_run)
    assert clip == home / "out" / "c1.m4a"
    (argv,) = calls
    assert argv[1:9] == ["-f", "m4af", "-d", "aac", "-b", "64000", "-c", "1"]
    assert sorted(p.name for p in (home / "out").iterdir()) == ["c1.m4a"]


def test_a_failed_afconvert_keeps_the_wav_and_leaves_no_temp(home: Path) -> None:
    wav = home / "in.wav"
    _wav(wav)

    def failing(argv: list[str], **_kw: object) -> None:
        Path(argv[-1]).write_bytes(b"half")
        raise subprocess.CalledProcessError(1, argv)

    with patch.object(render.shutil, "which", return_value="/usr/bin/afconvert"):
        clip = render.convert(wav, home / "out" / "c1", run=failing)
    assert clip == home / "out" / "c1.wav"
    assert sorted(p.name for p in (home / "out").iterdir()) == ["c1.wav"]


# --- prune ---------------------------------------------------------------------------------


def _clip(home: Path, name: str, size: int, age_s: float, now: float) -> Path:
    p = render.room_dir(ROOM) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * size)
    p.with_suffix(".json").write_text("{}")
    os.utime(p, (now - age_s, now - age_s))
    os.utime(p.with_suffix(".json"), (now - age_s, now - age_s))
    return p


def test_prune_takes_the_old_first_then_the_oldest_to_the_cap_and_never_the_new_clip(home: Path) -> None:
    now = time.time()
    mb = 1024 * 1024
    old = _clip(home, "old.m4a", mb, 25 * 3600, now)
    a = _clip(home, "a.m4a", mb, 300, now)
    b = _clip(home, "b.m4a", mb, 200, now)
    new = _clip(home, "new.m4a", 3 * mb, 0, now)
    out = render.prune(24, 2, now=now, keep=new)
    assert (out.aged, out.over_cap) == (1, 2)
    assert not old.exists() and not a.exists() and not b.exists() and new.exists()
    assert not old.with_suffix(".json").exists() and new.with_suffix(".json").exists()


def test_prune_removes_a_card_with_no_clip_after_a_minute_and_an_old_temp(home: Path) -> None:
    now = time.time()
    d_ = render.room_dir(ROOM)
    d_.mkdir(parents=True)
    lone, fresh, tmp = d_ / "gone.json", d_ / "racing.json", d_ / ".x.1234.m4a"
    for p, age in ((lone, 120), (fresh, 5), (tmp, 7200)):
        p.write_text("{}")
        os.utime(p, (now - age, now - age))
    render.prune(24, 200, now=now)
    assert not lone.exists() and fresh.exists() and not tmp.exists()


def test_prune_leaves_the_job_queue_alone(home: Path) -> None:
    job = render.write_job(_job())
    os.utime(job, (1, 1))
    render.prune(1, 0.000001, now=time.time())
    assert job.exists()


def test_limits_take_positive_numbers_only() -> None:
    assert render.limits({}) == (24.0, 200.0)
    assert render.limits({"render_keep_hours": 2, "render_max_mb": 50.5}) == (2.0, 50.5)
    assert render.limits({"render_keep_hours": True, "render_max_mb": -1}) == (24.0, 200.0)


# --- the daemon ----------------------------------------------------------------------------


def _run_job(job: dict, synth: object = _synth_ok) -> tuple[str, Path]:
    path = render.write_job(job)
    with patch.object(d, "daemon_generate_speech", synth), patch.object(render.shutil, "which", return_value=None):
        return d.render_job(path, {}), path


def test_the_daemon_makes_the_clip_writes_its_card_and_the_outcome_and_removes_the_job(home: Path) -> None:
    word, path = _run_job(_job())
    assert word == "rendered" and not path.exists()
    clip = render.room_dir(ROOM) / "outbox-1.wav"
    card = json.loads(clip.with_suffix(".json").read_text())
    assert card["text"] == "Shipped the render command today."
    assert card["file"] == "outbox-1.wav" and card["format"] == "wav" and card["ledger_id"] == "led1"
    assert card["duration_s"] == 0.5 and card["playback_rate"] == 1.8
    (hit,) = [o for o in ledger.outcomes(ROOM) if o.get("id") == "led1"]
    assert hit["outcome"] == "rendered" and hit["render_id"] == "outbox-1" and hit["path"] == str(clip)
    assert not list(d.AUDIO_TMP_DIR.glob("*.wav"))  # the synthesis WAV is not left behind


def test_a_failed_synthesis_is_a_failed_outcome_and_no_clip(home: Path) -> None:
    word, path = _run_job(_job(), synth=lambda *a, **kw: False)
    assert word == "failed" and not path.exists()
    assert not render.room_dir(ROOM).exists()
    assert [o["outcome"] for o in ledger.outcomes(ROOM)] == ["failed"]


def test_a_job_older_than_the_keep_window_is_dropped_unmade(home: Path) -> None:
    word, _ = _run_job(_job(timestamp=time.time() - 25 * 3600))
    assert word == "dropped"
    (hit,) = ledger.outcomes(ROOM)
    assert (hit["outcome"], hit["reason"]) == ("dropped", "stale")


def test_an_unreadable_job_is_removed(home: Path) -> None:
    render.queue_dir().mkdir(parents=True)
    bad = render.queue_dir() / "1.0-bad.json"
    bad.write_text("[]")
    assert d.render_job(bad, {}) == "dropped" and not bad.exists()


# --- the command ---------------------------------------------------------------------------


def _args(**kw: object) -> argparse.Namespace:
    base = {"from_file": None, "id": None, "wait": 5.0, "done": None}
    return argparse.Namespace(**{**base, **kw})


def _cli(args: argparse.Namespace, *, healthy: bool = True) -> int:
    from claude_code_tts import cli

    with (
        patch("claude_code_tts.audio.daemon_healthy", return_value=healthy),
        patch.object(cli, "get_session_id", return_value=ROOM),
    ):
        try:
            cli.cmd_render(args)
        except SystemExit as e:
            return int(e.code or 0)
    return 0


def test_render_waits_for_the_daemon_and_prints_the_clip(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = home / "write-up.md"
    src.write_text("# Today\n\nThe render command makes a clip for the poster to attach.\n")
    stop = threading.Event()

    def daemon() -> None:
        while not stop.is_set():
            for job in render.pending_jobs():
                with patch.object(d, "daemon_generate_speech", _synth_ok), patch.object(
                    render.shutil, "which", return_value=None
                ):
                    d.render_job(job, {})
            stop.wait(0.05)

    t = threading.Thread(target=daemon, daemon=True)
    t.start()
    try:
        rc = _cli(_args(from_file=str(src), id="c4a6"))
    finally:
        stop.set()
        t.join(5)
    out = capsys.readouterr().out.strip().splitlines()[-1]  # the daemon thread logs to stdout here too
    assert rc == 0 and out == str(render.room_dir(ROOM) / "c4a6.wav")
    (row,) = [r for r in ledger.read(ROOM) if r.get("event") == "render"]
    assert row["render_id"] == "c4a6" and row["text"].startswith("# Today")  # in full, before the filter


def test_render_with_no_daemon_queues_nothing(home: Path) -> None:
    src = home / "w.md"
    src.write_text("Something worth saying out loud.")
    assert _cli(_args(from_file=str(src), id="x1"), healthy=False) == 1
    assert render.pending_jobs() == []


@pytest.mark.parametrize("kw", [{"id": "x"}, {"from_file": "f"}, {"from_file": "f", "id": "../x"}, {"done": "a/b"}])
def test_render_usage_is_exit_2(home: Path, kw: dict) -> None:
    assert _cli(_args(**kw)) == 2


def test_render_wait_0_queues_and_exits_1(home: Path) -> None:
    src = home / "w.md"
    src.write_text("Something worth saying out loud.")
    assert _cli(_args(from_file=str(src), id="x1", wait=0)) == 1
    (job,) = render.pending_jobs()
    assert render.read_job(job)["text"] == "Something worth saying out loud."  # type: ignore[index]


def test_done_deletes_the_clip_and_its_card_and_says_1_when_nothing_is_there(home: Path) -> None:
    clip = render.room_dir(ROOM) / "c1.m4a"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"aac")
    clip.with_suffix(".json").write_text("{}")
    assert _cli(_args(done="c1")) == 0
    assert not clip.exists() and not clip.with_suffix(".json").exists()
    assert _cli(_args(done="c1")) == 1


# --- one chunk per pass --------------------------------------------------------------------


def test_render_chunks_are_sentences_and_a_long_one_is_cut_at_words() -> None:
    assert d.render_chunks("One. Two!  Three?") == ["One.", "Two!", "Three?"]
    long = " ".join(["word"] * 200)  # 999 characters, no full stop
    chunks = d.render_chunks(long, limit=100)
    assert all(len(c) <= 100 for c in chunks) and " ".join(chunks) == long
    assert d.render_chunks("   ") == []


def test_a_word_longer_than_a_chunk_is_cut_at_the_limit() -> None:
    """codex-tts, 12-05, on 9.99.1: filter_text("z" * 10000) came back as one 10,000-character chunk."""
    from claude_code_tts.filter import filter_text

    text = filter_text("z" * 10000)
    chunks = d.render_chunks(text)
    assert chunks and all(len(c) <= d.RENDER_CHUNK_CHARS for c in chunks)
    assert "".join(chunks) == text
    mixed = d.render_chunks("a " + "z" * 250 + " b c", limit=100)
    assert mixed == ["a", "z" * 100, "z" * 100, "z" * 50 + " b c"]
    assert d.render_chunks("z" * 200, limit=100) == ["z" * 100, "z" * 100], "an exact multiple leaves no empty chunk"


def test_a_long_render_does_not_hold_the_loop(home: Path) -> None:
    """codex-tts, 12-05, on 9.99.0: while a long clip is made, queued speech still plays and the loop beats."""
    import importlib.util

    from tests import loop_passes

    spec = importlib.util.spec_from_file_location("test_pause_ledger", Path(__file__).parent / "test_pause_ledger.py")
    assert spec is not None and spec.loader is not None
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)

    _state_dir, queue_dir, spoken, patches = harness.loop_harness(home, {})
    n = 40
    words = "A reply that must not wait for the clip."
    render.write_job(_job("long", text=" ".join(f"Render chunk {i}." for i in range(n))))
    (queue_dir / f"{time.time():.6f}_reply0001.json").write_text(json.dumps(
        {"id": "reply0001", "session_id": "alice--claude--a", "project": "p", "text": words, "timestamp": time.time()}))
    for p in patches:
        p.start()
    runner = None
    try:
        with patch.object(render.shutil, "which", return_value=None):
            runner = harness.start_loop()
            assert loop_passes.wait_for(lambda: words in spoken, timeout=10)
            at = spoken.index(words)
            assert at < n // 2, f"the reply played after {at} of {n} chunks: the render held the loop"
            assert loop_passes.wait_for(lambda: (render.room_dir(ROOM) / "long.wav").exists(), timeout=10)
    finally:
        if runner is not None:
            harness.stop_loop(runner)
        for p in reversed(patches):
            p.stop()
    assert sum(1 for s in spoken if s.startswith("Render chunk")) == n, "every chunk made once"
    (hit,) = [o for o in ledger.outcomes(ROOM) if o.get("id") == "led1"]
    assert hit["outcome"] == "rendered"
