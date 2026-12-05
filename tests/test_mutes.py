"""mutes.py: every mute in one store that no other writer reaches, written by one authority (9.100.0).

codex-tts, 2026-12-05 (5518, 79dc): a speed or pronounce write rewrote the whole file a mute
lived in and could put an unmuted copy back; across a sandbox's mount no lock reaches the Mac.
These are the conditions it set for the review: each erasure red before and green after, the
same-host and cross-host paths, the daemon down, a retried operation, the outcome on a timeout
and a failure, and a host id that tells a sandbox sharing the mount from the Mac.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading

import pytest

import claude_code_tts.config as config_mod
import tests.test_daemon_integration as _integ
from claude_code_tts import daemon as daemon_mod
from claude_code_tts import mutes
from claude_code_tts.state import may_play, read_playback_state, write_playback_state

daemon_env = _integ.daemon_env  # the shared fixture, registered under its own name in this module

ROOM = "alice--claude--notes"
OTHER = "alice--claude--widgets"


@pytest.fixture
def home(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions.d"
    sessions.mkdir()
    for sid in (ROOM, OTHER):
        (sessions / f"{sid}.json").write_text(json.dumps({"persona": "claude-chill"}))
    monkeypatch.setattr(config_mod, "TTS_SESSIONS_DIR", sessions)
    monkeypatch.setattr(mutes, "_RETRY", {}, raising=False)  # the daemon's memory of failed tries starts empty
    config_mod.save_raw_config({"mode": "queue", "muted": False, "default_muted": False})
    return sessions


def _elsewhere(monkeypatch) -> None:
    """This process is a sandbox: same hostname as the daemon's machine, another boot."""
    host, _, _ = mutes.host_id().partition("|")
    mutes.HOST_FILE.write_text(json.dumps({"host_id": f"{host}|another-boot"}))


# --- The erasures: a whole-file writer that read before the mute, writing after it ---


def test_a_speed_write_that_read_before_the_mute_cannot_unmute(home):
    stale = config_mod.session_read(ROOM)  # what session_set read, before the mute
    assert config_mod.set_session_muted(ROOM, True)["ok"]
    stale["speed"] = 2.0  # and what it writes after: the old file, unmuted, whole
    config_mod.atomic_write_json(config_mod.session_file(ROOM), stale)
    assert "muted" not in config_mod.session_read(ROOM), "the old key was erased, as before 9.100.0"
    assert mutes.resolve(ROOM) is True
    assert config_mod.load_config(ROOM).muted is True


def test_a_pronounce_write_that_read_before_mute_all_cannot_unmute(home):
    stale = config_mod.load_raw_config()
    assert mutes.run({"op": "all", "muted": True})["ok"]
    stale["pronounce"] = {"Connery": "Con-ner-ee"}
    config_mod.save_raw_config(stale)  # config.json's muted false again
    assert config_mod.load_raw_config()["muted"] is False
    assert mutes.all_state()["muted"] is True
    assert mutes.resolve("alice--claude--brand-new") is True


# --- Reading: an entry wins, an old key with no entry is read as before ---


def test_with_no_entry_the_old_key_is_read_and_the_migration_runs_once(home):
    config_mod.session_file(OTHER).write_text(json.dumps({"muted": True, "muted_from": {"command": "old"}}))
    assert mutes.entry(OTHER) is None and mutes.resolve(OTHER) is True
    assert mutes.migrate_once() is True and mutes.migrate_once() is False
    assert mutes.entry(OTHER) == {"muted": True, "muted_from": {"command": "old"}, "at": mutes.entry(OTHER)["at"]}
    config_mod.session_file(OTHER).write_text("{}")  # a stale writer drops the old key
    assert mutes.resolve(OTHER) is True
    assert mutes.skew(OTHER) == "", "an old key that is gone is no disagreement"


def test_an_older_wheels_mute_is_named_where_an_entry_disagrees(home):
    assert config_mod.set_session_muted(ROOM, False)["ok"]
    config_mod.session_file(ROOM).write_text(json.dumps({"muted": True}))  # 9.94.1's /tts-mute
    assert mutes.resolve(ROOM) is False
    assert mutes.skew(ROOM) == (
        "sessions.d says muted (an older claude-tts?); mutes.d says on, and mutes.d decides"
    )


def test_unmute_all_clears_flags_so_each_session_follows_the_global_mute(home):
    assert config_mod.set_session_muted(ROOM, True)["ok"]
    assert mutes.run({"op": "all", "muted": False})["ok"]
    assert mutes.session_flag(ROOM) is None and mutes.entry(ROOM)["muted"] is None
    assert mutes.resolve(ROOM) is False


def test_a_mute_over_a_mute_keeps_its_first_writer(home):
    mutes.run({"op": "session", "sessions": [ROOM], "muted": True, "source": {"command": "first"}})
    mutes.run({"op": "session", "sessions": [ROOM], "muted": True, "source": {"command": "second"}})
    assert mutes.session_origin(ROOM) == {"command": "first"}


# --- Where an operation runs ---


def test_on_the_daemons_machine_an_operation_runs_here_and_queues_nothing(home):
    out = mutes.run({"op": "session", "sessions": [ROOM], "muted": True})
    assert out["ok"] and out["where"] == "here"
    assert not list(mutes.OPS_DIR.glob("*.json"))
    assert mutes.resolve(ROOM) is True


def test_same_hostname_another_boot_is_a_remote_caller(home, monkeypatch):
    """A sandbox's hostname can match the Mac's; the boot id tells them apart."""
    assert mutes.on_daemon_host() is True
    _elsewhere(monkeypatch)
    assert mutes.on_daemon_host() is False
    mutes.HOST_FILE.unlink()
    assert mutes.on_daemon_host() is False, "no daemon has written its host: queue"
    assert mutes.host_id().split("|", 1)[1], "the boot id is read on this machine"


def test_away_from_the_daemon_an_operation_is_queued_and_one_daemon_pass_applies_it(home, monkeypatch):
    _elsewhere(monkeypatch)
    out = mutes.run({"op": "session", "sessions": [ROOM], "muted": True}, wait_s=0)
    assert out["ok"] is False and out["queued"] is True
    assert mutes.resolve(ROOM) is False, "nothing written by the sandbox itself"
    [applied] = mutes.apply_queued()
    assert applied["ok"] and applied["where"] == "daemon" and applied["id"] == out["id"]
    assert mutes.outcome_of(out["id"])["ok"] is True
    assert mutes.resolve(ROOM) is True and not list(mutes.OPS_DIR.glob("*.json"))


def test_a_caller_away_from_the_daemon_waits_for_the_outcome(home, monkeypatch):
    _elsewhere(monkeypatch)
    passes = threading.Event()

    def daemon_passes():
        while not passes.is_set():
            mutes.apply_queued()
            passes.wait(0.02)

    t = threading.Thread(target=daemon_passes)
    t.start()
    try:
        out = mutes.run({"op": "session", "sessions": [ROOM], "muted": True}, wait_s=10)
    finally:
        passes.set()
        t.join(5)
    assert out["ok"] and out["where"] == "daemon"


def test_a_retried_operation_is_applied_once_and_answered_with_the_first_outcome(home, monkeypatch):
    _elsewhere(monkeypatch)
    mutes.queue({"op": "session", "sessions": [ROOM], "muted": True, "id": "retry-1"})
    first = mutes.apply_queued()[0]
    mutes.queue({"op": "session", "sessions": [ROOM], "muted": False, "id": "retry-1"})  # the same id again
    assert mutes.apply_queued() == []
    assert mutes.outcome_of("retry-1") == first and mutes.resolve(ROOM) is True
    assert not list(mutes.OPS_DIR.glob("*.json")), "the duplicate file is removed"


class _Crash(BaseException):
    """The daemon dying: not an Exception, so nothing on the way out catches it."""


def _crash_after_apply(monkeypatch) -> tuple[dict, object]:
    """The next outcome write dies after the operation was applied: what it was about to write, and the real writer."""
    seen: dict = {}
    real = mutes.record_outcome

    def dying(op_id: str, out: dict) -> None:
        seen.update(out)
        raise _Crash

    monkeypatch.setattr(mutes, "record_outcome", dying)
    return seen, real


def _store() -> dict:
    """mutes.d and the hold's list as written, the times aside."""
    snap = {
        p.name: {k: v for k, v in json.loads(p.read_text()).items() if k != "at"}
        for p in sorted(mutes.MUTES_DIR.glob("*.json"))
    }
    snap["let_through"] = read_playback_state().get("let_through")
    return snap


def test_a_toggle_replayed_after_a_crash_before_its_outcome_does_not_flip_back(home, monkeypatch):
    """codex-tts, 12-05 (849f): the daemon dies between the global mute's write and its outcome."""
    _elsewhere(monkeypatch)
    op = mutes.toggle_all_op()
    assert op == {"op": "toggle_all", "from": False, "to": True}
    op_id = mutes.queue({**op, "id": "toggle-1"})
    seen, real = _crash_after_apply(monkeypatch)
    with pytest.raises(_Crash):
        mutes.apply_queued()
    assert mutes.all_state()["muted"] is True and mutes.outcome_of(op_id) is None, "applied, no outcome"
    monkeypatch.setattr(mutes, "record_outcome", real)  # the daemon starts again
    [replayed] = mutes.apply_queued()
    assert replayed["id"] == op_id and replayed["ok"] and replayed["result"] == seen["result"] == {"muted": True}
    assert mutes.all_state()["muted"] is True, "not flipped back"
    assert not list(mutes.OPS_DIR.glob("*.json"))


def test_a_timed_out_toggle_retried_from_the_same_read_flips_once(home, monkeypatch):
    """A caller whose wait ended retries with a new id; both carry the state it read, so the second does nothing."""
    _elsewhere(monkeypatch)
    op = mutes.toggle_all_op()
    first = mutes.run(op, wait_s=0)
    second = mutes.run(op, wait_s=0)
    assert first["queued"] and second["queued"] and first["id"] != second["id"]
    outs = mutes.apply_queued()
    assert [o["ok"] for o in outs] == [True, True] and [o["result"] for o in outs] == [{"muted": True}] * 2
    assert mutes.all_state()["muted"] is True


def test_a_toggle_read_before_another_mute_ends_where_its_caller_asked(home):
    op = mutes.toggle_all_op()  # the menu read "on" and asks for muted
    assert mutes.run({"op": "all", "muted": True})["ok"]  # `mute --all` lands first
    before = (mutes.MUTES_DIR / f"{mutes.ALL}.json").read_text()
    assert mutes.run(op)["result"] == {"muted": True}, "not flipped back to on"
    assert (mutes.MUTES_DIR / f"{mutes.ALL}.json").read_text() == before, "nothing written"
    for bad in ({"op": "toggle_all"}, {"op": "toggle_all", "from": True, "to": True}):
        assert mutes.run(bad)["ok"] is False, f"refused: {bad}"


@pytest.mark.parametrize(
    "op",
    [
        {"op": "session", "sessions": [ROOM], "muted": True, "source": {"command": "first"}},
        {"op": "session", "sessions": [ROOM], "muted": False},
        {"op": "all", "muted": True, "source": {"command": "all"}},
        {"op": "all", "muted": False},
        {"op": "room", "room": "notes", "on": False, "source": {"command": "room"}},
        {"op": "room", "room": "notes", "on": True},
        {"op": "let", "rooms": ["notes"]},
        {"op": "off_list", "sessions": [ROOM]},
        {"op": "inherit", "session": "alice--claude--rebuilt", "from": OTHER},
        {"op": "toggle_all", "from": False, "to": True},
    ],
    ids=lambda op: f"{op['op']}-{op.get('muted', op.get('on', ''))}",
)
def test_every_operation_replayed_after_a_crash_gives_the_same_state_and_outcome(home, monkeypatch, op):
    """The crash window for each operation: applied, the outcome never written, the same id applied again."""
    mutes.write_session(OTHER, True, {"command": "earlier"})
    mutes.write_session(ROOM, OTHER == ROOM)
    write_playback_state(paused=True, paused_by="user", let_through=["notes", "widgets"])
    _elsewhere(monkeypatch)
    op_id = mutes.queue({**op, "id": "crash-1"})
    seen, real = _crash_after_apply(monkeypatch)
    with pytest.raises(_Crash):
        mutes.apply_queued()
    after_crash = _store()
    assert mutes.outcome_of(op_id) is None and list(mutes.OPS_DIR.glob("*.json")), "applied, still queued"
    monkeypatch.setattr(mutes, "record_outcome", real)  # the daemon starts again
    [replayed] = mutes.apply_queued()
    assert replayed["ok"] is seen["ok"] is True
    assert replayed["result"] == seen["result"]
    assert _store() == after_crash
    assert mutes.outcome_of(op_id) == replayed


def test_a_replay_never_writes_over_a_mute_made_after_its_plan(home, monkeypatch):
    """A sandbox's unmute is applied, the daemon dies before the outcome, JMO mutes on the Mac, the daemon restarts."""
    mutes.write_session(ROOM, True, {"command": "earlier"})
    write_playback_state(paused=True, paused_by="user", let_through=["widgets"])
    _elsewhere(monkeypatch)
    op_id = mutes.queue({"op": "room", "room": "notes", "on": True, "id": "unmute-1"})
    seen, real = _crash_after_apply(monkeypatch)
    with pytest.raises(_Crash):
        mutes.apply_queued()
    assert mutes.resolve(ROOM) is False and read_playback_state()["let_through"] == ["widgets", "notes"]
    mutes.HOST_FILE.write_text(json.dumps({"host_id": mutes.host_id()}))  # on the Mac, while no daemon runs
    assert mutes.run({"op": "room", "room": "notes", "on": False, "source": {"command": "jmo"}})["ok"]
    monkeypatch.setattr(mutes, "record_outcome", real)
    [replayed] = mutes.apply_queued()
    assert replayed["id"] == op_id and replayed["result"] == seen["result"]
    assert mutes.resolve(ROOM) is True and mutes.session_origin(ROOM) == {"command": "jmo"}, "the later mute stands"
    assert read_playback_state()["let_through"] == ["widgets"], "the list the later mute left"


# --- A plan whose writes fail part way (codex-tts 9f06): never given up, never reported done ---


def _fail_session_writes(monkeypatch, *, after: int) -> dict:
    """The disk refuses every mutes.d session entry write after the first `after` (ENOSPC); what landed and what failed."""
    real = mutes.atomic_write_json
    seen: dict = {"landed": [], "failed": 0, "on": True}

    def writer(path, data):
        if seen["on"] and path.parent == mutes.MUTES_DIR and path.stem != mutes.ALL:
            if len(seen["landed"]) >= after:
                seen["failed"] += 1
                raise OSError(28, "No space left on device")
            seen["landed"].append(path.stem)
        return real(path, data)

    monkeypatch.setattr(mutes, "atomic_write_json", writer)
    return seen


# What MUTE_ALL's plan leaves from _start_state, every write made: what a finished retry must equal.
MUTED_ALL_STORE = {
    f"{mutes.ALL}.json": {"muted": True, "default_muted": True},
    f"{ROOM}.json": {"muted": True, "muted_from": {"command": "mute --all"}},
    f"{OTHER}.json": {"muted": True, "muted_from": {"command": "mute --all"}},
    "let_through": None,  # an empty list is written as no list (state.py)
}


def _due_now(op_id: str) -> None:
    """The failed operation's next try is due now, instead of after its backoff."""
    mutes._RETRY[op_id] = (mutes._RETRY[op_id][0], 0.0)


def _start_state() -> None:
    mutes.write_session(OTHER, False)
    mutes.write_session(ROOM, False)
    write_playback_state(paused=True, paused_by="user", let_through=["notes", "widgets"])


MUTE_ALL = {"op": "all", "muted": True, "source": {"command": "mute --all"}}


def test_a_queued_plan_that_fails_after_a_write_landed_is_kept_and_finished_with_its_planned_outcome(
    home, monkeypatch
):
    _start_state()
    _elsewhere(monkeypatch)
    fault = _fail_session_writes(monkeypatch, after=1)
    real_queue, passes = mutes.queue, []

    def queue_then_a_daemon_pass(op: dict) -> str:  # the daemon's pass lands inside the caller's wait
        op_id = real_queue(op)
        passes.append(mutes.apply_queued())
        return op_id

    monkeypatch.setattr(mutes, "queue", queue_then_a_daemon_pass)
    waiting = mutes.run(MUTE_ALL, wait_s=0)
    op_id = waiting["id"]
    assert passes == [[]], "no outcome: not done, not given up"
    assert waiting["ok"] is False and waiting["queued"], waiting
    assert waiting["reason"].startswith("queued; the daemon applied it in part and retries from its saved plan (try 1:")
    assert len(fault["landed"]) == 1 and fault["failed"] == 1, "one session entry landed, the next was refused"
    assert mutes.all_state()["muted"] is True, "the global entry landed before the failure"
    assert mutes.outcome_of(op_id) is None
    [kept] = list(mutes.OPS_DIR.glob("*.json"))
    saved = json.loads(kept.read_text())
    assert saved["plan"]["result"] == {"sessions": 2, "off_list": ["notes", "widgets"]}
    assert saved["tries"] == 1 and "No space left" in saved["last_error"]
    assert read_playback_state()["let_through"] == ["notes", "widgets"], "the list moves last; not yet"

    fault["on"] = False  # the disk has room again
    _due_now(op_id)
    [done] = mutes.apply_queued()
    assert done["id"] == op_id and done["ok"] and done["result"] == saved["plan"]["result"]
    assert mutes.outcome_of(op_id) == done and not list(mutes.OPS_DIR.glob("*.json"))
    assert _store() == MUTED_ALL_STORE, "the state the plan makes with no fault"


def test_a_plan_that_keeps_failing_is_never_reported_done_and_backs_off(home, monkeypatch):
    _start_state()
    _elsewhere(monkeypatch)
    op_id = mutes.queue({**MUTE_ALL, "id": "partial-2"})
    _fail_session_writes(monkeypatch, after=1)
    lines: list[str] = []
    assert mutes.apply_queued(log=lines.append) == []
    assert mutes.apply_queued(log=lines.append) == [], "the next try is not due yet: skipped, no write"
    assert mutes._RETRY[op_id][0] == 1
    monkeypatch.setattr(mutes, "_retry_delay", lambda tries: 0.0)
    _due_now(op_id)
    for _ in range(6):
        assert mutes.apply_queued(log=lines.append) == []
    assert mutes._RETRY[op_id][0] == 7 and mutes.outcome_of(op_id) is None
    assert json.loads(next(mutes.OPS_DIR.glob("*.json")).read_text())["tries"] == 7
    assert [ln.split("(try ")[1].split(")")[0] for ln in lines] == ["1", "2", "4"], "logged at 1, 2, 4: bounded"
    assert all("not finished" in ln for ln in lines) and not any("applied" in ln.split(":")[0] for ln in lines)


def test_the_backoff_doubles_to_a_minute_and_is_jittered():
    for tries, top in ((1, 0.5), (2, 1.0), (3, 2.0), (8, 60.0), (40, 60.0)):
        d = mutes._retry_delay(tries)
        assert top / 2 <= d <= top, (tries, d)


def test_a_plan_run_here_that_fails_part_way_is_saved_for_the_daemon_and_says_so(home, monkeypatch):
    """On the daemon's machine there was no saved plan at all: now one is written ahead and the daemon finishes it."""
    _start_state()
    fault = _fail_session_writes(monkeypatch, after=1)
    out = mutes.run(MUTE_ALL)
    assert out["ok"] is False and out["retry"] and out["partial"] and out["queued"], out
    assert "the daemon finishes it" in out["reason"] and mutes.outcome_of(out["id"]) is None
    [kept] = list(mutes.OPS_DIR.glob("*.json"))
    planned = json.loads(kept.read_text())["plan"]["result"]

    fault["on"] = False
    [done] = mutes.apply_queued()
    assert done["id"] == out["id"] and done["ok"] and done["result"] == planned
    assert not list(mutes.OPS_DIR.glob("*.json"))
    assert _store() == MUTED_ALL_STORE


def test_a_finished_retry_never_writes_over_a_mute_made_after_its_plan(home, monkeypatch):
    """The plan unmutes both sessions; JMO mutes one on the Mac while the disk is full for it; the retry leaves his mute."""
    mutes.write_session(ROOM, True, {"command": "earlier"})
    mutes.write_session(OTHER, True, {"command": "earlier"})
    _elsewhere(monkeypatch)
    op_id = mutes.queue({"op": "session", "sessions": [OTHER, ROOM], "muted": False, "id": "partial-3"})
    fault = _fail_session_writes(monkeypatch, after=1)
    assert mutes.apply_queued() == []
    assert fault["landed"] == [OTHER] and mutes.resolve(OTHER) is False and mutes.resolve(ROOM) is True
    fault["on"] = False
    mutes.HOST_FILE.write_text(json.dumps({"host_id": mutes.host_id()}))  # on the Mac
    assert mutes.run({"op": "session", "sessions": [ROOM], "muted": True, "source": {"command": "jmo"}})["ok"]
    his = (mutes.MUTES_DIR / f"{ROOM}.json").read_bytes()
    _due_now(op_id)
    [done] = mutes.apply_queued()
    assert done["id"] == op_id and done["ok"]
    assert (mutes.MUTES_DIR / f"{ROOM}.json").read_bytes() == his, "the later mute's entry stands, untouched"
    assert mutes.resolve(ROOM) is True and mutes.resolve(OTHER) is False


def test_a_run_here_that_finishes_leaves_no_file_for_the_daemon(home):
    assert mutes.run(MUTE_ALL)["ok"]
    assert not list(mutes.OPS_DIR.glob("*.json")) and mutes.apply_queued() == []


@pytest.mark.parametrize(
    "plan",
    [
        "not a plan",
        {"entries": {}, "result": {}},
        {"at": 1.0, "entries": {}},
        {"at": 1.0, "entries": {}, "result": {}, "all": {"muted": "yes"}},
        {"at": 1.0, "entries": {}, "result": {}, "list": {"before": ["a"], "after": "everyone"}},
    ],
    ids=["shape", "no-time", "no-result", "global", "list"],
)
def test_a_saved_plan_in_another_shape_is_refused_and_writes_nothing(home, monkeypatch, plan):
    """voice-ops/ is on a mount other writers reach: a saved plan is checked before it is executed."""
    mutes.OPS_DIR.mkdir(parents=True, exist_ok=True)
    (mutes.OPS_DIR / "1.0-planted.json").write_text(json.dumps({"op": "all", "muted": True, "id": "planted", "plan": plan}))
    mutes.migrate_once()  # the migration's own write is not the plan's
    before = _store()
    [out] = mutes.apply_queued()
    assert out["ok"] is False and "saved plan unreadable" in out["reason"]
    assert _store() == before and not list(mutes.OPS_DIR.glob("*.json"))


def test_an_operation_not_on_the_list_is_refused_with_its_reason(home, monkeypatch):
    with pytest.raises(ValueError):
        mutes.run({"op": "speed", "value": 2})
    mutes.OPS_DIR.mkdir(parents=True, exist_ok=True)
    (mutes.OPS_DIR / "1.0-planted.json").write_text(json.dumps({"op": "rm", "id": "planted"}))
    (mutes.OPS_DIR / "2.0-garbled.json").write_text("{not json")
    outs = {o["id"]: o for o in mutes.apply_queued()}
    assert outs["planted"]["ok"] is False and "not an operation" in outs["planted"]["reason"]
    assert outs["garbled"]["ok"] is False and outs["garbled"]["reason"] == "unreadable operation file"
    assert not list(mutes.OPS_DIR.glob("*.json"))


def _hold_voice_lock() -> int:
    """Another writer holding the voice lock (its own open file, as another process would)."""
    config_mod.VOICE_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(config_mod.VOICE_LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_a_held_lock_is_a_failed_outcome_here_and_a_retry_on_the_daemons_next_pass(home, monkeypatch):
    monkeypatch.setattr(mutes, "LOCK_TIMEOUT_S", 0.05)
    fd = _hold_voice_lock()
    try:
        here = mutes.run({"op": "session", "sessions": [ROOM], "muted": True})
        assert here["ok"] is False and here["reason"].startswith("voice lock:")
        assert mutes.resolve(ROOM) is False, "nothing written"
        op_id = mutes.queue({"op": "session", "sessions": [ROOM], "muted": True})
        assert mutes.apply_queued() == [] and mutes.outcome_of(op_id) is None, "left queued"
    finally:
        os.close(fd)
    assert mutes.apply_queued()[0]["id"] == op_id and mutes.resolve(ROOM) is True


def test_a_wait_that_ends_first_says_queued_and_the_cli_exits_1(home, monkeypatch, capsys):
    from claude_code_tts.cli import main

    _elsewhere(monkeypatch)
    monkeypatch.setattr(mutes, "WAIT_S", 0.1)
    monkeypatch.setenv("CLAUDE_TTS_SESSION", ROOM)
    with pytest.raises(SystemExit) as e:
        main(["mute"])
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "Not applied: queued; the daemon has not applied it" in err and "Queued as voice op" in err
    assert len(list(mutes.OPS_DIR.glob("*.json"))) == 1, "and stays queued for the daemon"


def test_outcomes_older_than_a_day_are_pruned(home):
    done = mutes.OPS_DIR / "done"
    done.mkdir(parents=True)
    old, new = done / "old.json", done / "new.json"
    old.write_text("{}")
    new.write_text("{}")
    os.utime(old, (1, 1))
    mutes.apply_queued()
    assert not old.exists() and new.exists()


# --- The daemon: the mute decides at every play ---


def test_a_stale_let_list_cannot_make_a_muted_room_speak(home):
    """codex-tts 79dc: a stale playback.json write lists the room again; its reply is still not spoken."""
    assert config_mod.set_session_muted(ROOM, True)["ok"]
    write_playback_state(paused=True, paused_by="user", let_through=[ROOM])  # the stale write
    state = read_playback_state()
    msg = {"session_id": ROOM, "id": "m1", "text": "hello", "timestamp": 1.0}
    assert may_play(state, ROOM, "", 1.0) is True, "the list lets it through"
    assert daemon_mod.muted_at_play(msg) is True, "the mute does not"
    assert daemon_mod.muted_at_play({**msg, "session_id": OTHER}) is False
    assert daemon_mod.muted_at_play({**msg, "lane": "now"}) is False, "a person's click"
    assert daemon_mod.muted_at_play({**msg, "source": "summon"}) is False, "a summon"


def test_the_global_mute_decides_at_play_and_default_muted_does_not(home):
    msg = {"session_id": "alice--claude--brand-new", "id": "m2", "text": "hi"}
    mutes.write_all(default_muted=True)
    assert daemon_mod.muted_at_play(msg) is False, "how a new session starts is the hook's call"
    mutes.write_all(muted=True)
    assert daemon_mod.muted_at_play(msg) is True


def test_a_mute_queued_while_the_daemon_was_down_is_applied_before_the_first_play(home, monkeypatch, daemon_env):
    """codex-tts 79dc: a sandbox mutes, no daemon runs; at its start the mute lands before anything plays."""
    from tests.test_supersede import _empty, _marking_player, _reply, _run

    _elsewhere(monkeypatch)
    out = mutes.run({"op": "session", "sessions": ["-room-a"], "muted": True}, wait_s=0)
    assert out["queued"]
    _reply("muted reply", session="-room-a")
    _reply("other reply", session="-room-b")
    player, _, _ = _marking_player(daemon_env["tmp_path"], 0.1)
    spoken = _run(daemon_env, player, _empty(daemon_env["queue_dir"]))
    assert spoken == ["other"]
    log = daemon_env["log_file"].read_text()
    assert mutes.outcome_of(out["id"])["ok"] is True
    assert log.index("Voice op session") < log.index("Muted, so not spoken: -room-a") < log.index("Speaking for ")


# --- The writers that ride on the store ---


def test_inherit_copies_the_old_sessions_mute_once(home):
    assert config_mod.set_session_muted(ROOM, True)["ok"]
    out = mutes.run({"op": "inherit", "session": "alice--claude--rebuilt", "from": ROOM})
    assert out["result"] == {"inherited": True} and mutes.resolve("alice--claude--rebuilt") is True
    again = mutes.run({"op": "inherit", "session": "alice--claude--rebuilt", "from": OTHER})
    assert again["result"] == {"inherited": False}


def test_the_marks_follow_the_store_not_the_old_keys(home):
    assert config_mod.set_session_muted(ROOM, True)["ok"]
    before = config_mod.voice_marks()
    config_mod.session_file(ROOM).write_text("{}")  # a stale whole-file write
    assert config_mod.voice_marks() == before
    assert [ROOM, True] in before


def test_a_session_id_that_is_not_one_is_refused(home):
    for bad in ("../config", ".hidden", "@all", "a/b"):
        out = mutes.run({"op": "session", "sessions": [bad], "muted": True})
        assert out["ok"] is False and "sessions" in out["reason"], bad
    written = {p.name for p in mutes.MUTES_DIR.iterdir()}
    assert written == {mutes.MIGRATED, f"{mutes.ALL}.json"}, "only the migration wrote, no session entry"
