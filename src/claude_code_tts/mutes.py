"""Every mute in one store, written by one authority (9.100.0).

codex-tts, 2026-12-05, on 9.98.3: a mute was a key inside files other writers rewrite whole. The
session mute was `muted` in sessions.d/<sid>.json, which `claude-tts speed`, persona and name
rewrite with no lock; the global mute and default_muted were keys of config.json, which persona
add, pronounce and the bridge's enable rewrite whole. A speed write that read the session file
before a mute and wrote it after put the old unmuted copy back, even on one machine. Across a
sandbox's mount no lock reaches the Mac at all (flock measured not to cross it, 2026-12-05).

So a mute has its own store, mutes.d/, that no other writer touches:
  mutes.d/<sid>.json  {"muted": true|false|null, "muted_from": {...}, "at": <epoch>}
  mutes.d/@all.json   {"muted": bool, "default_muted": bool, "at": <epoch>}
`muted` null is a session with no flag of its own (`unmute --all` clears flags so): it follows the
global mute. An entry wins; a session or key with no entry reads the old key (sessions.d `muted`,
config.json `muted` and `default_muted`), so an install from before 9.100.0 reads as it did. A
writer also copies the value into the old key, best effort, so an older claude-tts reading it
(a sandbox's pinned wheel) decides the same; the entry stays the truth if that copy is lost.

One authority writes the store, and the hold's let-through list moves that go with a mute
(roomvoice.py). Each write is an operation by name from OPS; nothing else is accepted. On the
daemon's machine (its host id, written at its start, equals ours) an operation runs here under
config.voice_lock. Anywhere else it is queued in voice-ops/ and the daemon applies it under the
same lock before it reads the speech queue, on each loop pass and at start before anything
plays, then writes its outcome in voice-ops/done/; the caller waits for that outcome.

Skew, stated: an older claude-tts writes only the old key, so its mute counts only for a session
that has no entry yet. status and `claude-tts voice` name such a disagreement.
"""

from __future__ import annotations

import json
import os
import random
import re
import socket
import subprocess
import time
import uuid
from pathlib import Path

from claude_code_tts import config as config_mod
from claude_code_tts.config import TTS_CONFIG_DIR, atomic_write_json

MUTES_DIR = TTS_CONFIG_DIR / "mutes.d"
OPS_DIR = TTS_CONFIG_DIR / "voice-ops"
HOST_FILE = TTS_CONFIG_DIR / "daemon-host.json"
ALL = "@all"
MIGRATED = ".migrated"
# An outcome is kept this long for a caller that waits or retries, then pruned on the next pass,
# so done/ stays the size of a day's mutes. A retry after that is applied again, which every
# operation allows: each sets a state, none flips one. toggle_all carries the state its caller
# read (from) and the one it asks for (to), so a replay after a crash, or a retry, flips nothing twice.
DONE_KEEP_S = 86400
WAIT_S = 10.0
LOCK_TIMEOUT_S = config_mod.VOICE_LOCK_TIMEOUT_S
# A Claude Code folder id begins with "-" (-Users-alice-code-notes); no id begins with "." or "@".
_SID_RE = re.compile(r"[0-9A-Za-z_-][0-9A-Za-z_.@+-]{0,199}")


def _done_dir() -> Path:
    return OPS_DIR / "done"


def valid_session(session_id: str) -> bool:
    """A session id that names a file in mutes.d and nothing else: no path, no leading dot or @."""
    return bool(_SID_RE.fullmatch(session_id or "")) and session_id != ALL


# --- Reading ---


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def entry(session_id: str) -> dict | None:
    """A session's entry in mutes.d, or None when it has none (the old key is read then)."""
    if not valid_session(session_id):
        return None
    return _read_json(MUTES_DIR / f"{session_id}.json")


def _legacy_flag(session_id: str) -> object:
    return config_mod.session_read(session_id).get("muted")


def session_flag(session_id: str) -> bool | None:
    """A session's own mute: True, False, or None for no flag of its own (it follows the global mute)."""
    e = entry(session_id)
    flag = e.get("muted") if e is not None else _legacy_flag(session_id)
    return None if flag is None else bool(flag)


def session_origin(session_id: str) -> dict | None:
    """Who muted the session and when (muted_from, 9.97.0), for a muted session that recorded it."""
    e = entry(session_id)
    src = e.get("muted_from") if e is not None else config_mod.session_read(session_id).get("muted_from")
    return src if isinstance(src, dict) else None


def all_state(raw: dict | None = None) -> dict:
    """The global mute and default_muted: @all's entry, else config.json's keys."""
    e = _read_json(MUTES_DIR / f"{ALL}.json")
    if raw is None:
        raw = config_mod.load_raw_config()
    out = {"muted": raw.get("muted") is True, "default_muted": bool(raw.get("default_muted"))}
    if e is not None:
        for key in out:
            if key in e:
                out[key] = e.get(key) is True
    return out


def resolve(session_id: str, raw: dict | None = None, *, has_file: bool | None = None) -> bool:
    """Whether a session is muted: its own flag, else the global mute, else default_muted for a new one.

    has_file None looks for the session's file in sessions.d (default_muted holds only for a
    session that has none, as before 9.100.0).
    """
    flag = session_flag(session_id)
    if flag is not None:
        return flag
    g = all_state(raw)
    if g["muted"]:
        return True
    if has_file is None:
        has_file = config_mod.session_file(session_id).exists()
    return g["default_muted"] and not has_file


def known_sessions() -> list[str]:
    """Every session id with a file in sessions.d or an entry in mutes.d, sorted."""
    ids: set[str] = set()
    for d in (config_mod.TTS_SESSIONS_DIR, MUTES_DIR):
        try:
            ids.update(p.stem for p in d.glob("*.json"))
        except OSError:
            pass
    ids.discard(ALL)
    return sorted(ids)


def marks() -> list[list[object]]:
    """Every session's own mute, the global mute and the default: the part of the bridge's let_rev a mute moves."""
    g = all_state()
    out: list[list[object]] = [["*default", g["default_muted"]], ["*global", g["muted"]]]
    for sid in known_sessions():
        flag = session_flag(sid)
        if flag is not None:
            out.append([sid, flag])
    return out


def skew(session_id: str) -> str:
    """Words for an old key that disagrees with its entry ('' when they agree or there is no entry).

    An older claude-tts writes only the old key; its mute does not count where an entry exists.
    """
    e = entry(session_id)
    if e is None:
        return ""
    legacy = _legacy_flag(session_id)
    if legacy is None or bool(legacy) == (e.get("muted") is True):
        return ""
    return (
        f"sessions.d says {'muted' if legacy else 'on'} (an older claude-tts?); "
        f"mutes.d says {'muted' if e.get('muted') is True else 'on'}, and mutes.d decides"
    )


# --- Writing: only inside an operation, under the voice lock ---


def _copy_to_legacy(session_id: str, flag: bool | None, source: dict | None) -> None:
    """Best effort: the old key says what the entry says, for an older reader. Never the truth."""
    try:
        sf = config_mod.session_file(session_id)
        data = config_mod.session_read(session_id)
        if flag is None:
            data.pop("muted", None)
            data.pop("muted_from", None)
        else:
            data["muted"] = flag
            if flag and source:
                data["muted_from"] = source
            elif not flag:
                data.pop("muted_from", None)
        if sf.exists() or flag is not None:
            atomic_write_json(sf, data)
    except OSError as e:
        config_mod.debug(f"mutes: old key of {session_id} not copied: {e}")


def session_entry(session_id: str, flag: bool | None, source: dict | None, now: float) -> dict:
    """The entry a session's mute write would leave: a mute over a mute keeps its first writer.

    `at` is when the entry was written (a replay after a crash skips an entry written later);
    when the session went silent is muted_from's own time.
    """
    if not valid_session(session_id):
        raise ValueError(f"not a session id: {session_id!r}")
    old = entry(session_id)
    if old is None:
        legacy = config_mod.session_read(session_id)
        old = {"muted": legacy.get("muted"), "muted_from": legacy.get("muted_from")}
    data: dict = {"muted": flag, "at": now}
    keep = old.get("muted_from") if old.get("muted") is True else None
    if flag is True:
        if isinstance(keep, dict):
            data["muted_from"] = keep
        elif source:
            data["muted_from"] = source
    return data


def _write_entry(session_id: str, data: dict) -> None:
    atomic_write_json(MUTES_DIR / f"{session_id}.json", data)
    _copy_to_legacy(session_id, data.get("muted"), data.get("muted_from"))


def _write_all_entry(data: dict) -> None:
    atomic_write_json(MUTES_DIR / f"{ALL}.json", data)
    try:  # the old keys too, for an older reader; config.json is rewritten whole by others
        raw = config_mod.load_raw_config()
        if raw:
            raw.update({k: data[k] for k in ("muted", "default_muted")})
            config_mod.save_raw_config(raw)
    except OSError as e:
        config_mod.debug(f"mutes: config.json's old keys not copied: {e}")


def write_session(session_id: str, flag: bool | None, source: dict | None = None) -> None:
    """Set a session's own mute now. Only inside an operation, or a test's setup."""
    _write_entry(session_id, session_entry(session_id, flag, source, time.time()))


def write_all(*, muted: bool | None = None, default_muted: bool | None = None) -> dict:
    """Set the global mute and/or default_muted now; the state afterwards. Only inside an operation, or a test's setup."""
    g = _all_entry(muted, default_muted, time.time())
    _write_all_entry(g)
    return {k: g[k] for k in ("muted", "default_muted")}


def _all_entry(muted: bool | None, default_muted: bool | None, now: float) -> dict:
    g = all_state()
    if muted is not None:
        g["muted"] = muted
    if default_muted is not None:
        g["default_muted"] = default_muted
    return {**g, "at": now}


def migrate_once() -> bool:
    """Every old flag with no entry becomes an entry, once; True when it ran now. Under the voice lock."""
    marker = MUTES_DIR / MIGRATED
    if marker.exists():
        return False
    MUTES_DIR.mkdir(parents=True, exist_ok=True)
    raw = config_mod.load_raw_config()
    if not (MUTES_DIR / f"{ALL}.json").exists() and ("muted" in raw or "default_muted" in raw):
        atomic_write_json(MUTES_DIR / f"{ALL}.json", {**all_state(raw), "at": time.time()})
    try:
        files = sorted(config_mod.TTS_SESSIONS_DIR.glob("*.json"))
    except OSError:
        files = []
    for sf in files:
        sid = sf.stem
        if not valid_session(sid) or (MUTES_DIR / f"{sid}.json").exists():
            continue
        data = _read_json(sf) or {}
        if "muted" in data:
            e: dict = {"muted": None if data["muted"] is None else bool(data["muted"]), "at": time.time()}
            if e["muted"] and isinstance(data.get("muted_from"), dict):
                e["muted_from"] = data["muted_from"]
            atomic_write_json(MUTES_DIR / f"{sid}.json", e)
    marker.write_text(f"{time.time()}\n")
    return True


# --- Operations: each is planned whole, then executed ---
#
# codex-tts, 12-05 (849f): a daemon that dies after an operation's writes and before its outcome
# applies the same id again at its next pass. An operation that read the state when it ran gave
# another answer the second time (a toggle flipped back; a mute's "taken off the list" came back
# empty), and a write made on the Mac between the crash and the replay was written over.
#
# So an operation is a plan first: every entry it will write, stamped with the plan's time, the
# let-through list before and after, and the outcome. The plan is written into a file in
# voice-ops/ before anything else is (write ahead): the operation's own file for one the daemon
# applies, a new one for one run here, removed once its writes are made. A replay executes the
# saved plan: an entry written since the plan's time is skipped, the list moves only if it is
# still what the plan found, and the outcome is the plan's.
#
# codex-tts, 12-05 (9f06): a write that failed after earlier writes of the same plan had landed
# (a full disk, the mount gone) was a final failed outcome, and its file was removed: the store
# kept half a room's mute and nothing could finish it. Run here, there was no saved plan at all.
# Now a plan whose writes began is never given up: its file stays, the outcome says retry, and
# the daemon executes the same plan again on a later pass, backing off, until every write is
# made; only then is its outcome written, the plan's own.


def _person_list() -> list[str] | None:
    """The let-through list of a person's hold, or None when no person's hold is on."""
    from claude_code_tts.state import read_playback_state

    held = read_playback_state()
    if not (held.get("paused") and held.get("paused_by") == "user"):
        return None
    return [str(r) for r in held.get("let_through") or []]


def _plan(result: dict, now: float, *, entries: dict | None = None, all_entry: dict | None = None,
          before: list[str] | None = None, after: list[str] | None = None) -> dict:
    plan: dict = {"at": now, "entries": entries or {}, "all": all_entry, "result": result}
    if before is not None and after is not None and after != before:
        plan["list"] = {"before": before, "after": after}
    return plan


def _listed_for(session_ids: list[str], listed: list[str]) -> list[str]:
    """The entries of a let-through list that let one of these sessions through."""
    from claude_code_tts.state import lets_through

    return [e for e in listed if any(lets_through(s, [e]) for s in session_ids)]


def _plan_session(op: dict, now: float) -> dict:
    sids = [str(s) for s in op.get("sessions") or []]
    flag = op.get("muted")
    if not sids or flag not in (True, False, None) or not all(valid_session(s) for s in sids):
        raise ValueError("session needs sessions (ids) and muted true, false or null")
    entries = {sid: session_entry(sid, flag, op.get("source"), now) for sid in sids}
    listed = _person_list()
    gone = _listed_for(sids, listed) if flag is True and listed is not None else []
    after = [e for e in listed if e not in gone] if listed is not None else None
    return _plan({"sessions": sids, "off_list": gone}, now, entries=entries, before=listed, after=after)


def _plan_all(op: dict, now: float) -> dict:
    flag = op.get("muted")
    if flag not in (True, False):
        raise ValueError("all needs muted true or false")
    entries = {}
    for sid in known_sessions():
        if not valid_session(sid):
            continue
        if flag:
            entries[sid] = session_entry(sid, True, op.get("source"), now)
        elif session_flag(sid) is not None:
            entries[sid] = session_entry(sid, None, None, now)
    listed = _person_list()
    # Every room muted, so a person's hold lets nobody through (9.98.0).
    gone = list(listed) if flag and listed else []
    after: list[str] | None = [] if gone else None
    return _plan({"sessions": len(entries), "off_list": gone}, now, entries=entries,
                 all_entry=_all_entry(flag, flag, now), before=listed, after=after)


def toggle_all_op() -> dict:
    """The installer menu's toggle as an operation: the global mute the caller reads now, and its opposite."""
    now = all_state()["muted"]
    return {"op": "toggle_all", "from": now, "to": not now}


def _plan_toggle_all(op: dict, now: float) -> dict:
    """Set the global mute to `to`, the opposite of what the caller read (`from`); already there writes nothing.

    A toggle that read the state when it ran flipped it back on a replay, and a caller that timed
    out and retried flipped it twice (codex-tts 849f). The caller's read decides, so a toggle is
    the state its caller asked for.
    """
    frm, to = op.get("from"), op.get("to")
    if frm not in (True, False) or to is not (not frm):
        raise ValueError("toggle_all needs from (the global mute read) and to, its opposite")
    write = None if all_state()["muted"] == to else _all_entry(to, None, now)
    return _plan({"muted": to}, now, all_entry=write)


def _plan_room(op: dict, now: float) -> dict:
    from claude_code_tts.roomvoice import room_sessions

    room, on = op.get("room"), op.get("on")
    if not isinstance(room, str) or not room or on not in (True, False):
        raise ValueError("room needs room (a name) and on true or false")
    sessions = room_sessions(room)
    entries = {sid: session_entry(sid, not on, op.get("source"), now) for sid in sessions}
    listed = _person_list() if sessions else None
    after = None
    if listed is not None:
        mine = _listed_for(sessions, listed)
        if on and not mine:
            after = listed + [room]
        elif not on:
            after = [e for e in listed if e not in mine]
    return _plan({"found": bool(sessions)}, now, entries=entries, before=listed, after=after)


def _plan_let(op: dict, now: float) -> dict:
    """Each room let through whose voice is off is turned on, and under a person's hold listed."""
    from claude_code_tts.roomvoice import room_sessions

    rooms = [str(r) for r in op.get("rooms") or [] if isinstance(r, str)]
    raw = config_mod.load_raw_config()
    listed = _person_list()
    after = list(listed) if listed is not None else None
    entries: dict = {}
    turned = []
    for room in dict.fromkeys(rooms):
        sessions = room_sessions(room)
        if not sessions or not any(resolve(s, raw, has_file=True) for s in sessions):
            continue
        for sid in sessions:
            entries[sid] = session_entry(sid, False, None, now)
        if after is not None and not _listed_for(sessions, after):
            after.append(room)
        turned.append(room)
    return _plan({"turned_on": turned}, now, entries=entries, before=listed, after=after)


def _plan_off_list(op: dict, now: float) -> dict:
    sids = [str(s) for s in op.get("sessions") or []]
    listed = _person_list()
    gone = _listed_for(sids, listed) if listed is not None else []
    after = [e for e in listed if e not in gone] if listed is not None else None
    return _plan({"off_list": gone}, now, before=listed, after=after)


def _plan_inherit(op: dict, now: float) -> dict:
    sid, src = str(op.get("session") or ""), str(op.get("from") or "")
    if not (valid_session(sid) and valid_session(src)):
        raise ValueError("inherit needs session and from (ids)")
    e = entry(src)
    if entry(sid) is not None or e is None:
        return _plan({"inherited": False}, now)
    return _plan({"inherited": True}, now, entries={sid: {**e, "at": now}})


OPS = {
    "session": _plan_session,
    "all": _plan_all,
    "toggle_all": _plan_toggle_all,
    "room": _plan_room,
    "let": _plan_let,
    "off_list": _plan_off_list,
    "inherit": _plan_inherit,
}


def _newer(path: Path, at: float) -> bool:
    cur = _read_json(path)
    stamp = cur.get("at") if cur is not None else None
    return isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > at


def _execute(plan: dict, *, replay: bool) -> None:
    """Make a plan's writes. A replay skips an entry written since the plan, and a list another writer moved."""
    from claude_code_tts.state import write_playback_state

    at = float(plan.get("at") or 0)
    if plan.get("all") is not None and not (replay and _newer(MUTES_DIR / f"{ALL}.json", at)):
        _write_all_entry(plan["all"])
    for sid, data in (plan.get("entries") or {}).items():
        if not (valid_session(sid) and isinstance(data, dict) and data.get("muted") in (True, False, None)):
            continue
        if not (replay and _newer(MUTES_DIR / f"{sid}.json", at)):
            _write_entry(sid, data)
    move = plan.get("list")
    if move and (not replay or _list_untouched_since(at, move["before"])):
        write_playback_state(let_through=list(move["after"]))


def _list_untouched_since(at: float, before: list[str]) -> bool:
    """Whether the let-through list is as the plan found it and nobody wrote it since (state.py's let_through_at).

    A later writer that put it back as it was (a mute after a let) also wrote it, so a replay leaves it.
    """
    from claude_code_tts.state import read_playback_state

    stamp = read_playback_state().get("let_through_at")
    written_since = isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > at
    return not written_since and _person_list() == before


class _Partial(Exception):
    """A saved plan's writes began and did not all land: the plan stays saved, to be executed again."""


def _op_file(op_id: str) -> Path:
    return OPS_DIR / f"{time.time():.6f}-{op_id}.json"


def _checked_plan(plan: object) -> dict:
    """A saved plan in the shape _plan makes, else ValueError: voice-ops/ is on a mount other writers reach."""

    def names(v: object) -> bool:
        return isinstance(v, list) and all(isinstance(s, str) for s in v)

    if not isinstance(plan, dict):
        raise ValueError("saved plan unreadable: not an object")
    at, g, move = plan.get("at"), plan.get("all"), plan.get("list")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        raise ValueError("saved plan unreadable: no time")
    if not isinstance(plan.get("result"), dict) or not isinstance(plan.get("entries", {}), dict):
        raise ValueError("saved plan unreadable: no result or entries")
    if g is not None and not (isinstance(g, dict) and g.get("muted") in (True, False)
                              and g.get("default_muted") in (True, False)):
        raise ValueError("saved plan unreadable: the global entry")
    if move is not None and not (isinstance(move, dict) and names(move.get("before")) and names(move.get("after"))):
        raise ValueError("saved plan unreadable: the list move")
    return plan


def apply(op: dict, *, where: str = "here", journal: Path | None = None) -> dict:
    """Run one operation under the voice lock; its outcome. Never raises for a bad operation.

    Outcome: id, op, ok (applied), where ("here" or "daemon"), at, and result or reason. The plan
    is saved before its first write: into journal (the operation's file in voice-ops/) for one the
    daemon applies, which replays a plan already saved there; into a new file in voice-ops/ for
    one run here, removed once its writes are made.

    retry True: not applied yet, and not given up. Writes that failed after the plan's writes
    began leave the plan saved for the daemon to execute again (partial True; run here, also
    queued True); a failure before any write of the plan (journal only) leaves the operation
    queued as it was. skip True (journal only): another pass finished it, nothing done here.
    """
    op_id = str(op.get("id") or uuid.uuid4().hex)
    name = op.get("op")
    out: dict = {"id": op_id, "op": name, "ok": False, "where": where}
    planner = OPS.get(name) if isinstance(name, str) else None
    if planner is None:
        out["reason"] = f"not an operation this store accepts: {name!r}"
        out["at"] = time.time()
        return out
    queued_file = journal is not None
    own = began = False
    try:
        with config_mod.voice_lock(LOCK_TIMEOUT_S):
            if journal is not None:  # read again under the lock: a run here may have finished it
                if outcome_of(op_id) is not None or not journal.exists():
                    return {**out, "skip": True, "at": time.time()}
                op = _read_json(journal) or op
            migrate_once()
            saved = op.get("plan") if journal is not None else None
            if saved is not None:
                plan, replay = _checked_plan(saved), True
            else:
                plan, replay = planner(op, time.time()), False
                body = {k: v for k, v in op.items() if k != "plan"}
                own = journal is None
                target = _op_file(op_id) if journal is None else journal
                atomic_write_json(target, {**body, "id": op_id, "plan": plan})
                if own:
                    journal = target
            began = True
            try:
                _execute(plan, replay=replay)
            except Exception as e:  # noqa: BLE001  the plan is saved; whatever stopped it, it is finished later
                raise _Partial(f"{type(e).__name__}: {e}") from e
            out["result"] = plan["result"]
            out["ok"] = True
            if own and journal is not None:
                try:
                    journal.unlink()
                except OSError:
                    pass  # the daemon replays it: the same writes, each skipped where a later one landed
    except TimeoutError as e:
        out["reason"] = f"voice lock: {e}"
    except _Partial as e:
        out.update(retry=True, partial=True)
        if own:
            out["queued"] = True
            out["reason"] = f"applied in part ({e}); the daemon finishes it from its saved plan"
        else:
            out["reason"] = f"applied in part ({e}); kept to finish from its saved plan"
    except ValueError as e:
        out["reason"] = str(e)
    except OSError as e:
        out["reason"] = str(e)
        if queued_file and not began:
            out["retry"] = True  # nothing of the plan was written: the operation stays queued
    out["at"] = time.time()
    return out


# --- Where an operation runs ---

_HOST_ID: str | None = None


def _boot_id() -> str:
    """This boot of this machine: Linux's boot_id, macOS's kern.boottime seconds; '' when unread."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    try:
        out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"sec\s*=\s*(\d+)", out)
    return m.group(1) if m else ""


def host_id() -> str:
    """hostname and boot: a sandbox sharing the mount, or a VM named like the Mac, differs by its boot."""
    global _HOST_ID
    if _HOST_ID is None:
        _HOST_ID = f"{socket.gethostname()}|{_boot_id()}"
    return _HOST_ID


def write_host_file() -> None:
    """The daemon at start: this machine is where operations run in-process."""
    atomic_write_json(HOST_FILE, {"host_id": host_id(), "pid": os.getpid(), "at": time.time()})


def on_daemon_host() -> bool:
    """Whether the daemon's machine is this one: its host file names our host id."""
    data = _read_json(HOST_FILE)
    return data is not None and data.get("host_id") == host_id()


def queue(op: dict) -> str:
    """Write an operation for the daemon to apply; its id. A plan is the daemon's to write, never the caller's."""
    if op.get("op") not in OPS:
        raise ValueError(f"not an operation this store accepts: {op.get('op')!r}")
    op_id = str(op.get("id") or uuid.uuid4().hex)
    body = {k: v for k, v in op.items() if k != "plan"}
    atomic_write_json(OPS_DIR / f"{time.time():.6f}-{op_id}.json", {**body, "id": op_id, "queued_at": time.time()})
    return op_id


def record_outcome(op_id: str, out: dict) -> None:
    """Write an operation's outcome, after it was applied and before its file is removed.

    A daemon that dies between the apply and this write leaves the operation queued, and the
    next pass applies the same id again; every operation is written to give the same state and
    the same outcome the second time (tests/test_mutes.py, the crash window).
    """
    atomic_write_json(_done_dir() / f"{op_id}.json", out)


def outcome_of(op_id: str) -> dict | None:
    return _read_json(_done_dir() / f"{op_id}.json")


def run(op: dict, *, wait_s: float = WAIT_S) -> dict:
    """Apply an operation where the authority is: here on the daemon's machine, else through the daemon.

    Away from it the caller waits up to wait_s for the outcome; one not there by then comes back
    ok False, queued True: the daemon applies it when it next runs, before anything plays.
    ValueError for a name not in OPS (a usage error, nothing written).
    """
    if op.get("op") not in OPS:
        raise ValueError(f"not an operation this store accepts: {op.get('op')!r}")
    if on_daemon_host():
        return apply(op, where="here")
    op_id = queue(op)
    deadline = time.monotonic() + wait_s
    while True:
        done = outcome_of(op_id)
        if done is not None:
            return done
        if time.monotonic() >= deadline:
            note = _pending_note(op_id) or {}
            reason = f"queued; the daemon has not applied it after {wait_s:g}s (is it running?)"
            if note.get("tries"):
                reason = (f"queued; the daemon applied it in part and retries from its saved plan "
                          f"(try {note['tries']}: {note.get('last_error')})")
            return {"id": op_id, "op": op.get("op"), "ok": False, "queued": True, "where": "daemon", "reason": reason}
        time.sleep(0.05)  # sleep-ok: polling for the daemon's outcome file


# A queued operation that failed in part (apply's retry): its failed tries and when the next is due
# (monotonic). The daemon's memory only; a restarted daemon tries each at once, then backs off again.
_RETRY: dict[str, tuple[int, float]] = {}
RETRY_MAX_S = 60.0


def _retry_delay(tries: int) -> float:
    """0.5 s doubling to RETRY_MAX_S, jittered down by up to half, so a failing disk is not hammered each pass."""
    return min(RETRY_MAX_S, 0.5 * 2 ** (tries - 1)) * random.uniform(0.5, 1.0)


def _note_try(path: Path, tries: int, reason: str) -> None:
    """Write the failed try into the operation's file beside its plan, for a caller waiting on it. Best effort."""
    data = _read_json(path)
    if data is None:
        return
    try:
        atomic_write_json(path, {**data, "tries": tries, "last_error": reason, "last_try_at": time.time()})
    except OSError:
        pass


def _pending_note(op_id: str) -> dict | None:
    """The queued file of an operation, when one is there: its failed tries, if any."""
    try:
        files = sorted(OPS_DIR.glob(f"*-{op_id}.json"))
    except OSError:
        return None
    return _read_json(files[-1]) if files else None


def apply_queued(log=None) -> list[dict]:
    """The daemon: apply every queued operation in order, write each outcome; the outcomes.

    Before each read of the speech queue and at start, so nothing plays past a mute asked for
    earlier. An id that already has an outcome (a retry) is not applied again. A lock held past
    its timeout leaves the operation queued for the next pass. One whose writes failed in part
    (or whose plan could not be saved) stays queued with its plan, gets no outcome, and is tried
    again once its backoff (_retry_delay) is due; its failed tries are written into its file.
    The operation files a run here leaves (it failed in part, or died) are finished the same way.
    Also migrates once, and prunes outcomes older than DONE_KEEP_S.
    """
    done_dir = _done_dir()
    outcomes = []
    try:
        pending = sorted(OPS_DIR.glob("*.json"))
    except OSError:
        pending = []
    if not (MUTES_DIR / MIGRATED).exists():
        try:
            with config_mod.voice_lock():
                migrate_once()
        except TimeoutError:
            pass
    for path in pending:
        op = _read_json(path)
        op_id = str(op["id"]) if op is not None and op.get("id") else path.stem.split("-", 1)[-1]
        if outcome_of(op_id) is not None:
            path.unlink(missing_ok=True)
            continue
        if time.monotonic() < _RETRY.get(op_id, (0, 0.0))[1]:
            continue  # failed in part on an earlier pass; its next try is not due
        out = apply(op, where="daemon", journal=path) if op else {
            "id": op_id, "op": None, "ok": False, "where": "daemon", "at": time.time(),
            "reason": "unreadable operation file",
        }
        if out.get("skip"):
            path.unlink(missing_ok=True)  # finished by a run here, or by an earlier pass
            _RETRY.pop(op_id, None)
            continue
        if not out["ok"] and str(out.get("reason", "")).startswith("voice lock:"):
            continue  # held by another writer: tried again on the next pass
        if out.get("retry"):
            tries = _RETRY.get(op_id, (0, 0.0))[0] + 1
            _RETRY[op_id] = (tries, time.monotonic() + _retry_delay(tries))
            _note_try(path, tries, str(out.get("reason")))
            if log is not None and tries & (tries - 1) == 0:  # tries 1, 2, 4, 8...: the log stays bounded
                log(f"Voice op {out['op']} {op_id[:8]} not finished (try {tries}), kept: {out.get('reason')}")
            continue
        _RETRY.pop(op_id, None)
        record_outcome(op_id, out)
        path.unlink(missing_ok=True)
        outcomes.append(out)
        if log is not None:
            log(f"Voice op {out['op']} {op_id[:8]}: {'applied' if out['ok'] else 'not applied: ' + str(out.get('reason'))}")
    listed = {p.stem.split("-", 1)[-1] for p in pending}
    for gone in [k for k in _RETRY if k not in listed]:
        _RETRY.pop(gone, None)  # its file was removed by hand: nothing left to retry
    now = time.time()
    try:
        for old in done_dir.glob("*.json"):
            try:
                if now - old.stat().st_mtime > DONE_KEEP_S:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        pass
    return outcomes
