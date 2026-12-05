"""The selective hold (JMO 2026-10-02): hold everyone, let named rooms through, the kraken releases all."""

from __future__ import annotations

import argparse
import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import claude_code_tts.daemon as d
import claude_code_tts.state as st
from claude_code_tts.mic_watcher import MicWatcher
from claude_code_tts.state import hold, let_rooms, lets_through, may_play, release, room_tag
from tests import loop_passes
from tests.test_mic_watcher import _logged, _start_tailing


class TestRoomKey:
    @pytest.mark.parametrize(
        "sid, tag",
        [
            ("alice--claude--claude-code-tts", "tts"),
            ("alice--claude--notes", "notes"),
            ("bob--claude--k8s", "k8s"),
            ("plain", "plain"),
            ("claude-code-x", "x"),
        ],
    )
    def test_room_tag(self, sid, tag):
        assert room_tag(sid) == tag

    def test_lets_through_by_tag_full_id_or_last_segment(self):
        sid = "alice--claude--claude-code-tts"
        assert lets_through(sid, ["tts"])
        assert lets_through(sid, ["claude-code-tts"])
        assert lets_through(sid, [sid])
        assert not lets_through(sid, ["jmo", "notes"])
        assert not lets_through(sid, [])
        assert not lets_through(sid, None)


class TestMayPlay:
    def test_not_paused_everyone_plays(self):
        assert may_play({"paused": False}, "a--b--c")

    def test_a_mic_hold_holds_everyone_even_the_let_through(self):
        assert not may_play({"paused": True, "paused_by": "mic", "let_through": ["c"]}, "a--b--c")

    def test_a_hand_hold_lets_only_the_list_through(self):
        state = {"paused": True, "paused_by": "user", "let_through": ["c"]}
        assert may_play(state, "a--b--c")
        assert not may_play(state, "a--b--d")
        assert not may_play({"paused": True, "paused_by": "user"}, "a--b--c")

    def test_a_recording_under_a_hand_hold_holds_the_let_through_too(self):
        state = {"paused": True, "paused_by": "user", "let_through": ["c"], "mic_held": True}
        assert not may_play(state, "a--b--c")


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    f = tmp_path / "playback.json"
    monkeypatch.setattr(st, "PLAYBACK_STATE_FILE", f)
    return f


class TestHoldAndRelease:
    def test_hold_holds_everyone_and_names_the_let_through(self, state_file):
        s = hold(["tts", "jmo"])
        assert s["paused"] is True and s["paused_by"] == "user" and s["let_through"] == ["tts", "jmo"]
        assert "paused_since" in s and "mic_held" not in s

    def test_bare_hold_clears_the_list(self, state_file):
        hold(["tts"])
        assert hold()["paused"] is True
        assert "let_through" not in st.read_playback_state()

    def test_let_rooms_adds_to_a_hold_and_holds_first_when_not_held(self, state_file):
        s = let_rooms(["tts"])
        assert s["paused"] and s["let_through"] == ["tts"]
        s = let_rooms(["jmo", "tts"])
        assert s["let_through"] == ["tts", "jmo"], "added once, order kept"

    def test_a_hold_over_a_mic_pause_keeps_the_recording(self, state_file):
        st.write_playback_state(paused=True, paused_by="mic")
        s = hold(["tts"])
        assert s["paused_by"] == "user" and s["mic_held"] is True
        assert not may_play(s, "x--claude-code-tts")

    def test_release_clears_everything(self, state_file):
        hold(["tts"])
        st.write_playback_state(mic_held=True)
        s = release()
        assert s["paused"] is False and s.get("paused_by") is None
        assert "let_through" not in s and "mic_held" not in s and "paused_since" not in s

    def test_set_paused_false_also_clears_the_list(self, state_file):
        hold(["tts"])
        st.set_paused(False)
        assert "let_through" not in st.read_playback_state()


class TestMicUnderAHandHold:
    def _watcher(self, tmp_path, monkeypatch, state):
        log_file = tmp_path / "handy.log"
        log_file.write_text("")
        monkeypatch.setattr("claude_code_tts.mic_watcher.HANDY_LOG", log_file)
        rec = tmp_path / "recordings"
        rec.mkdir()

        def write_state(**kwargs):
            state.update(kwargs)

        return MicWatcher(
            log_fn=MagicMock(),
            read_playback_state=lambda: dict(state),
            write_playback_state=write_state,
            resume_delay_ms=50,
            recordings_dir=rec,
        ), log_file

    def test_a_recording_flags_the_hold_and_its_end_clears_the_flag(self, tmp_path, monkeypatch):
        state = {"paused": True, "paused_by": "user", "let_through": ["tts"]}
        w, log_file = self._watcher(tmp_path, monkeypatch, state)
        _start_tailing(w)
        try:
            with open(log_file, "a") as f:
                f.write("[DEBUG] TranscribeAction::start called for binding: transcribe\n")
            assert _wait_for(lambda: state.get("mic_held") is True)
            assert state["paused_by"] == "user"
            assert not may_play(state, "x--claude-code-tts")
            with open(log_file, "a") as f:
                f.write("[DEBUG] TranscribeAction::stop called for binding: transcribe\n")
            assert _wait_for(lambda: _logged(w, "manual pause active"))
            assert state["paused"] is True and state["paused_by"] == "user", "the hand hold stays"
            assert not state.get("mic_held")
            assert may_play(state, "x--claude-code-tts")
        finally:
            w.stop()

    @pytest.mark.parametrize("press", ["pause", "hold --let"])
    def test_a_persons_pause_over_a_mic_hold_keeps_the_recording_and_its_start(self, tmp_path, press):
        """A plain pause over a mic hold dropped the recording through 9.92.2: a later let, a click or
        a summon spoke into the dictation, and the cap's clock never started."""
        with patch.object(st, "PLAYBACK_STATE_FILE", tmp_path / "playback.json"):
            st.write_playback_state(paused=True, paused_by="mic")
            began = st.read_playback_state()["paused_since"]
            if press == "pause":
                st.set_paused(True)
                hold(["b"])
            else:
                hold(["b"])
            state = st.read_playback_state()
            assert state["paused_by"] == "user" and state["let_through"] == ["b"]
            assert state.get("mic_held") is True, "the dictation is still open"
            assert state["mic_held_since"] == began, "and the cap counts from its start"
            assert not may_play(state, "alice--claude--b"), "the let-through room waits for it"
            st.write_playback_state(mic_held=False)  # the stop line, as _resume_after_mic writes it
            state = st.read_playback_state()
            assert state["paused"] is True and state["paused_by"] == "user" and may_play(state, "alice--claude--b")


def _enqueue(queue_dir: Path, text: str, session_id: str, ago: float = 0.0) -> Path:
    ts = time.time() - ago
    f = queue_dir / f"{ts:.6f}_{abs(hash(text)) % 10**8:08x}.json"
    tmp = f.with_suffix(".tmp")  # whole or not at all: the loop deletes a half-written file
    tmp.write_text(json.dumps({"id": f"{abs(hash(text)) % 10**8:08x}", "session_id": session_id,
                               "project": "p", "text": text, "timestamp": ts}))
    tmp.rename(f)
    return f


def _ledger_helpers():
    """loop_harness and stop_loop from test_pause_ledger, loaded by path (tests is not a package)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("test_pause_ledger", Path(__file__).parent / "test_pause_ledger.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod.loop_harness, mod.stop_loop


def _wait_for(pred, timeout=5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class TestLoopLetsRoomsThrough:
    def test_held_rooms_wait_let_through_rooms_play_and_the_kraken_frees_all(self, tmp_path):
        loop_harness, stop_loop = _ledger_helpers()

        state_dir, queue_dir, spoken, patches = loop_harness(tmp_path, {})
        for p in patches:
            p.start()
        try:
            st.write_playback_state(paused=False, paused_by=None, audio_pid=None, current_message=None)

            def run():
                d._shutdown_requested = False
                d._daemon_mode = True
                d.daemon_loop()

            runner = threading.Thread(target=run, daemon=True)
            runner.start()
            assert _wait_for(lambda: (state_dir / "daemon.heartbeat").exists()), "loop never reached its idle pass"
            assert loop_passes.wait_passes(2), "the loop stopped passing"

            hold(["b"])
            _enqueue(queue_dir, "a waits", "alice--claude--a")
            _enqueue(queue_dir, "b speaks", "alice--claude--b")
            assert _wait_for(lambda: "b speaks" in spoken)
            assert loop_passes.wait_passes(3), "the loop stopped passing"
            assert spoken == ["b speaks"], "a's message must wait while held"

            st.write_playback_state(mic_held=True)
            _enqueue(queue_dir, "b waits for the recording", "alice--claude--b")
            assert loop_passes.wait_passes(3), "the loop stopped passing"
            assert spoken == ["b speaks"], "a recording under the hold holds the let-through room too"
            st.write_playback_state(mic_held=False)
            assert _wait_for(lambda: "b waits for the recording" in spoken)
            assert "a waits" not in spoken

            release()
            assert _wait_for(lambda: "a waits" in spoken)
            # spoken is synthesis: the prefetch can make "a waits" while "b waits..." still
            # plays, a pass before the one that logs the resume (CI macOS 3.12, 2026-10-21).
            assert _wait_for(lambda: "Resumed with" in (state_dir / "daemon.log").read_text())
        finally:
            stop_loop(runner)
            for p in reversed(patches):
                p.stop()
        assert "letting b through" in (state_dir / "daemon.log").read_text()

    def test_a_restart_keeps_the_hold_and_who_it_lets_through(self, tmp_path):
        """An upgrade mid-hold: the new daemon starts on a person's hold that lets one room through.

        The hold itself must stand (paused, by whom, since when, the let-through list), not only
        the queue it holds: a start that dropped it would play every room's held speech at once.
        """
        loop_harness, stop_loop = _ledger_helpers()

        state_dir, queue_dir, spoken, patches = loop_harness(tmp_path, {})
        for p in patches:
            p.start()
        runner = None
        try:
            st.write_playback_state(paused=True, paused_by="user", let_through=["b"], audio_pid=None, current_message=None)
            began = time.time() - 600
            raw = json.loads((state_dir / "playback.json").read_text())
            raw["paused_since"] = began
            (state_dir / "playback.json").write_text(json.dumps(raw))
            # Older than max_age (300 s) by the clock, younger than the hold: only the hold keeps it.
            held = _enqueue(queue_dir, "a waits", "alice--claude--a", ago=400)
            _enqueue(queue_dir, "b speaks", "alice--claude--b")

            def run():
                d._shutdown_requested = False
                d._daemon_mode = True
                d.daemon_loop()

            runner = threading.Thread(target=run, daemon=True)
            runner.start()
            assert _wait_for(lambda: "b speaks" in spoken), "the let-through room must play after the start"
            assert loop_passes.wait_passes(3), "the loop stopped passing"
            assert spoken == ["b speaks"] and held.exists(), "a's message must still be held"
            state = st.read_playback_state()
            assert (state.get("paused"), state.get("paused_by"), state.get("let_through")) == (True, "user", ["b"])
            assert state.get("paused_since") == began
        finally:
            if runner is not None:
                stop_loop(runner)
            for p in reversed(patches):
                p.stop()

    def test_a_hold_keeps_the_newest_max_depth_of_what_it_holds(self, tmp_path):
        """2026-10-19: a four-hour focus held 731 messages under max_depth 20; the count only grew."""
        loop_harness, stop_loop = _ledger_helpers()

        state_dir, queue_dir, spoken, patches = loop_harness(tmp_path, {})
        for p in patches:
            p.start()
        try:
            st.write_playback_state(paused=False, paused_by=None, audio_pid=None, current_message=None)
            hold(["b"])

            def run():
                d._shutdown_requested = False
                d._daemon_mode = True
                d.daemon_loop()

            runner = threading.Thread(target=run, daemon=True)
            runner.start()
            assert _wait_for(lambda: (state_dir / "daemon.heartbeat").exists())
            held = [_enqueue(queue_dir, f"a held {i}", "alice--claude--a") for i in range(25)]
            _enqueue(queue_dir, "b speaks", "alice--claude--b")
            assert _wait_for(lambda: "b speaks" in spoken)
            assert _wait_for(lambda: len(list(queue_dir.glob("*.json"))) == 20)
            assert loop_passes.wait_passes(3), "the loop stopped passing"
            assert [f.exists() for f in held] == [False] * 5 + [True] * 20, "the oldest five go, the newest twenty wait"
            assert not any(t.startswith("a held") for t in spoken), "still held, nothing of a's played"
        finally:
            stop_loop(runner)
            for p in reversed(patches):
                p.stop()
        assert (state_dir / "daemon.log").read_text().count("Queue overflow, removed") == 5

    def test_a_new_prompt_in_a_held_room_drops_its_older_reply_while_held(self, tmp_path):
        """2026-10-20: under a bare hold 36 supersede controls waited, counted as waiting, never applied."""
        import claude_code_tts.msgqueue as mq

        loop_harness, stop_loop = _ledger_helpers()
        state_dir, queue_dir, spoken, patches = loop_harness(tmp_path, {})
        for p in patches:
            p.start()
        try:
            st.write_playback_state(paused=False, paused_by=None, audio_pid=None, current_message=None)
            hold([])

            def run():
                d._shutdown_requested = False
                d._daemon_mode = True
                d.daemon_loop()

            runner = threading.Thread(target=run, daemon=True)
            runner.start()
            assert _wait_for(lambda: (state_dir / "daemon.heartbeat").exists())
            stale = _enqueue(queue_dir, "a's old reply", "alice--claude--a")
            other = _enqueue(queue_dir, "c waits", "alice--claude--c")
            time.sleep(0.01)
            mq.write_supersede_message("alice--claude--a")
            assert _wait_for(lambda: not stale.exists())
            assert _wait_for(lambda: [f.name for f in queue_dir.glob("*.json")] == [other.name]), "the control is taken"
            assert spoken == []
        finally:
            stop_loop(runner)
            for p in reversed(patches):
                p.stop()

    @pytest.mark.parametrize("held_by", ["a recording under a hand hold", "a mic hold"])
    def test_a_reply_that_waited_through_a_recording_speaks_after_the_prompt_it_made(self, tmp_path, held_by):
        """2026-10-23 12:47:41 and 12:49:23 PDT: Haley's turn ended as JMO began to dictate, her
        reply waited for the recording, and the prompt the recording made dropped it as stale."""
        import claude_code_tts.msgqueue as mq

        loop_harness, stop_loop = _ledger_helpers()
        state_dir, queue_dir, spoken, patches = loop_harness(tmp_path, {})
        for p in patches:
            p.start()
        try:
            st.write_playback_state(paused=False, paused_by=None, audio_pid=None, current_message=None)
            if held_by == "a recording under a hand hold":
                hold(["b"])

            def run():
                d._shutdown_requested = False
                d._daemon_mode = True
                d.daemon_loop()

            runner = threading.Thread(target=run, daemon=True)
            runner.start()
            assert _wait_for(lambda: (state_dir / "daemon.heartbeat").exists())
            assert loop_passes.wait_passes(2), "the loop stopped passing"  # startup clears a mic hold it finds
            if held_by == "a mic hold":
                st.write_playback_state(paused=True, paused_by="mic")
            else:
                st.write_playback_state(mic_held=True)
            # Her turn ended 4 s before he began; another message had the speaker meanwhile.
            reply = _enqueue(queue_dir, "b's verdict", "alice--claude--b", ago=4.0)
            control = mq.write_supersede_message("alice--claude--b")  # the prompt his dictation made
            assert control is not None and _wait_for(lambda: not control.exists()), "the control is taken"
            assert loop_passes.wait_passes(3), "the loop stopped passing"
            assert reply.exists() and spoken == [], "held while he speaks, and not dropped"
            if held_by == "a mic hold":
                st.write_playback_state(paused=False, paused_by=None)
            else:
                st.write_playback_state(mic_held=False)
            assert _wait_for(lambda: "b's verdict" in spoken)
        finally:
            stop_loop(runner)
            for p in reversed(patches):
                p.stop()
        log = (state_dir / "daemon.log").read_text()
        assert "through a recording, never heard" in log and "Dropped stale message" not in log

    def test_a_recording_under_a_hand_hold_that_never_ends_is_capped_and_the_hold_stays(self, tmp_path):
        """2026-11-22 18:28Z: a recording began under JMO's hand hold and Handy logged no stop and
        saved no file; the cap read only a mic hold, so the room he let through waited 5 h 45 m,
        until he ended the recording in Handy. The cap now ends the recording flag; his hold, and
        whom it lets through, stay as they were."""
        loop_harness, stop_loop = _ledger_helpers()
        state_dir, queue_dir, spoken, patches = loop_harness(tmp_path, {"mic_pause_max_s": 1.5})
        for p in patches:
            p.start()
        try:
            st.write_playback_state(paused=False, paused_by=None, audio_pid=None, current_message=None)

            def run():
                d._shutdown_requested = False
                d._daemon_mode = True
                d.daemon_loop()

            runner = threading.Thread(target=run, daemon=True)
            runner.start()
            assert _wait_for(lambda: (state_dir / "daemon.heartbeat").exists())
            assert loop_passes.wait_passes(2), "the loop stopped passing"  # startup clears a recording flag it finds
            hold(["b"])
            st.write_playback_state(mic_held=True)
            _enqueue(queue_dir, "a waits for the hand hold", "alice--claude--a")
            _enqueue(queue_dir, "b waits for the recording", "alice--claude--b")
            assert loop_passes.wait_passes(3), "the loop stopped passing"
            assert spoken == [], "the recording holds the let-through room while it is young"
            assert _wait_for(lambda: "b waits for the recording" in spoken), "the cap never ended the recording"
            state = st.read_playback_state()
            assert state["paused"] is True and state["paused_by"] == "user", "the hand hold stays"
            assert state.get("let_through") == ["b"], "and still lets b through"
            assert "mic_held" not in state and "mic_held_since" not in state
            assert loop_passes.wait_passes(3), "the loop stopped passing"
            assert "a waits for the hand hold" not in spoken
        finally:
            stop_loop(runner)
            for p in reversed(patches):
                p.stop()
        log = (state_dir / "daemon.log").read_text()
        assert "Recording under the hand hold open" in log and "the hand hold stays" in log

    def test_a_recording_stamps_when_it_began_and_the_loop_opens_its_span_there(self, tmp_path):
        """The loop can be synthesizing for seconds when a recording starts; the span is the watcher's."""
        with patch.object(st, "PLAYBACK_STATE_FILE", tmp_path / "playback.json"):
            hold(["b"])
            st.write_playback_state(mic_held=True)
            began = st.read_playback_state()["mic_held_since"]
            st.write_playback_state(mic_held=True)
            assert st.read_playback_state()["mic_held_since"] == began, "a second write keeps the start"
            state = {**st.read_playback_state(), "mic_held_since": began - 5.0}
            recordings = d.PauseLedger()
            d.mark_recording(recordings, state)
            assert recordings.held_since(began - 6.0, began) == pytest.approx(5.0)
            st.write_playback_state(mic_held=False)
            assert "mic_held_since" not in st.read_playback_state()
            d.mark_recording(recordings, st.read_playback_state())
            assert not recordings.paused, "the hand hold alone is not a recording"
            st.write_playback_state(mic_held=True)
            release()
            assert "mic_held_since" not in st.read_playback_state()

    @pytest.mark.parametrize(
        "state, msg, trimmed",
        [
            ({"paused": True, "paused_by": "user", "let_through": ["b"]}, {"session_id": "x--claude--a"}, True),
            ({"paused": True, "paused_by": "user", "let_through": ["b"]}, {"session_id": "x--claude--b"}, False),
            ({"paused": True, "paused_by": "mic", "let_through": ["b"]}, {"session_id": "x--claude--b"}, False),
            ({"paused": True, "paused_by": "user"}, {"session_id": "x--claude--a", "lane": "now"}, False),
            ({"paused": True, "paused_by": "user"}, {"session_id": "x--claude--a", "requeued": True}, False),
        ],
        ids=["held-room", "let-through", "let-through-under-a-recording", "now-block", "put-back-half-played"],
    )
    def test_what_a_hold_may_trim(self, state, msg, trimmed):
        assert d._trimmed_while_held(state, {"timestamp": 1.0, **msg}) is trimmed

    def test_a_put_back_message_is_marked_so_the_hold_keeps_it(self, tmp_path):
        with patch.object(d.msgqueue, "QUEUE_DIR", tmp_path), patch.object(d, "clear_current_message"), \
             patch.object(d, "log"):
            d.requeue_interrupted({"id": "aaaa0001", "session_id": "x--claude--a", "text": "t",
                                   "timestamp": 1.0, "audio_position": 2.0})
        [f] = list(tmp_path.glob("*.json"))
        msg = json.loads(f.read_text())
        assert msg["requeued"] is True and "audio_position" not in msg

    def test_a_held_rooms_interrupted_message_goes_back_to_the_queue(self, tmp_path):
        """Paused mid-sentence in room a, then b is let through: a's half message is not lost."""
        loop_harness, stop_loop = _ledger_helpers()

        state_dir, queue_dir, spoken, patches = loop_harness(tmp_path, {})
        for p in patches:
            p.start()
        try:
            st.write_playback_state(paused=False, paused_by=None, audio_pid=None, current_message=None)

            def run():
                d._shutdown_requested = False
                d._daemon_mode = True
                d.daemon_loop()

            runner = threading.Thread(target=run, daemon=True)
            runner.start()
            assert _wait_for(lambda: (state_dir / "daemon.heartbeat").exists())
            time.sleep(0.1)
            # A hand hold with a's message on deck, as if paused mid-play.
            hold(["b"])
            # The hold and the message on deck are two writes. A pass that read the state before
            # the hold would take a's message as not held and play it (seen under the gate's
            # load, 12-05), so the message goes on deck only once the loop has seen the hold.
            assert _wait_for(lambda: "Paused by" in (state_dir / "daemon.log").read_text())
            st.write_playback_state(current_message={
                "id": "aaaa0001", "session_id": "alice--claude--a", "project": "p", "text": "a was cut off",
                "timestamp": time.time() - 5, "audio_position": 1.0,
            })
            _enqueue(queue_dir, "b speaks", "alice--claude--b")
            assert _wait_for(lambda: "b speaks" in spoken)
            assert "a was cut off" not in spoken
            files = sorted(queue_dir.glob("*.json"))
            assert any("aaaa0001" in f.name for f in files), "a's message is back in the queue under its id"
            release()
            assert _wait_for(lambda: "a was cut off" in spoken)
        finally:
            stop_loop(runner)
            for p in reversed(patches):
                p.stop()
        assert "put back in the queue" in (state_dir / "daemon.log").read_text()


class TestCli:
    def test_hold_me_then_let_another_then_kraken(self, state_file, monkeypatch, capsys):
        from claude_code_tts import cli

        monkeypatch.setattr(cli, "get_session_id", lambda **_: "alice--claude--claude-code-tts")
        cli.cmd_hold(argparse.Namespace(let=None, me=True, clear=False))
        s = st.read_playback_state()
        assert s["paused"] and s["let_through"] == ["alice--claude--claude-code-tts"]
        assert "Letting through: tts" in capsys.readouterr().out
        cli.cmd_hold(argparse.Namespace(let=["jmo"], me=False, clear=False))
        assert st.read_playback_state()["let_through"] == ["alice--claude--claude-code-tts", "jmo"]
        cli.cmd_hold(argparse.Namespace(let=None, me=False, clear=True))
        assert "let_through" not in st.read_playback_state()
        out = capsys.readouterr().out
        assert "Nobody is let through" in out
        assert "No longer let through: alice--claude--claude-code-tts, jmo" in out
        cli.cmd_kraken(argparse.Namespace())
        assert st.read_playback_state()["paused"] is False
        assert "kraken is released" in capsys.readouterr().out

    def test_bare_hold_over_a_hold_is_a_question(self, state_file, capsys):
        """A bare `hold` typed as "who is held" once cleared a --let set two days before."""
        from claude_code_tts import cli

        hold(["jmo"])
        before = st.read_playback_state()
        cli.cmd_hold(argparse.Namespace(let=None, me=False, clear=False))
        assert st.read_playback_state() == before
        out = capsys.readouterr().out
        assert "Already held, nothing changed. Letting through: jmo" in out
        assert "No longer let through" not in out

    def test_bare_hold_holds_when_nobody_holds_and_over_a_mic_hold(self, state_file, capsys):
        from claude_code_tts import cli

        cli.cmd_hold(argparse.Namespace(let=None, me=False, clear=False))
        assert st.read_playback_state()["paused_by"] == "user"
        release()
        st.set_paused(True, "mic")
        cli.cmd_hold(argparse.Namespace(let=None, me=False, clear=False))
        s = st.read_playback_state()
        assert s["paused_by"] == "user" and s["mic_held"]
        assert "Already held" not in capsys.readouterr().out

    def test_clear_with_let_leaves_only_the_rooms_named(self, state_file, capsys):
        from claude_code_tts import cli

        hold(["jmo", "notes"])
        cli.cmd_hold(argparse.Namespace(let=["k8s"], me=False, clear=True))
        assert st.read_playback_state()["let_through"] == ["k8s"]
        assert "No longer let through: jmo, notes" in capsys.readouterr().out

    def test_status_names_the_let_through(self, state_file, monkeypatch, capsys):
        from claude_code_tts import cli

        hold(["jmo"])
        st.write_playback_state(mic_held=True)
        pb = st.read_playback_state()
        with patch.object(cli, "get_session_id", lambda **_: "x"), patch("claude_code_tts.state.read_playback_state", lambda: pb):
            try:
                cli.cmd_status(argparse.Namespace())
            except Exception:  # noqa: BLE001  config may be missing in a bare test env; the lines we need print first
                pass
        out = capsys.readouterr().out
        assert "Paused:   true (by user, recording)" in out
        assert "Letting through: jmo" in out
