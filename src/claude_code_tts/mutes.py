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
# operation allows: each sets a state, none toggles one, except toggle_all, whose caller waits.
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


def write_session(session_id: str, flag: bool | None, source: dict | None = None) -> None:
    """Set a session's own mute. A mute over a mute keeps its first writer; an unmute or a clear drops it."""
    if not valid_session(session_id):
        raise ValueError(f"not a session id: {session_id!r}")
    old = entry(session_id)
    if old is None:
        legacy = config_mod.session_read(session_id)
        old = {"muted": legacy.get("muted"), "muted_from": legacy.get("muted_from")}
    data: dict = {"muted": flag, "at": time.time()}
    keep = old.get("muted_from") if old.get("muted") is True else None
    if flag is True:
        if isinstance(keep, dict):
            data["muted_from"] = keep
            data["at"] = old.get("at", data["at"])
        elif source:
            data["muted_from"] = source
    atomic_write_json(MUTES_DIR / f"{session_id}.json", data)
    _copy_to_legacy(session_id, flag, data.get("muted_from"))


def write_all(*, muted: bool | None = None, default_muted: bool | None = None) -> dict:
    """Set the global mute and/or default_muted; the state afterwards."""
    g = all_state()
    if muted is not None:
        g["muted"] = muted
    if default_muted is not None:
        g["default_muted"] = default_muted
    atomic_write_json(MUTES_DIR / f"{ALL}.json", {**g, "at": time.time()})
    try:  # the old keys too, for an older reader; config.json is rewritten whole by others
        raw = config_mod.load_raw_config()
        if raw:
            raw.update(g)
            config_mod.save_raw_config(raw)
    except OSError as e:
        config_mod.debug(f"mutes: config.json's old keys not copied: {e}")
    return g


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


# --- Operations ---


def _op_session(op: dict) -> dict:
    sids = [str(s) for s in op.get("sessions") or []]
    flag = op.get("muted")
    if not sids or flag not in (True, False, None) or not all(valid_session(s) for s in sids):
        raise ValueError("session needs sessions (ids) and muted true, false or null")
    from claude_code_tts.roomvoice import take_off_the_list_here

    for sid in sids:
        write_session(sid, flag, op.get("source"))
    gone = take_off_the_list_here(sids) if flag is True else []
    return {"sessions": sids, "off_list": gone}


def _op_all(op: dict) -> dict:
    flag = op.get("muted")
    if flag not in (True, False):
        raise ValueError("all needs muted true or false")
    from claude_code_tts.state import read_playback_state, write_playback_state

    write_all(muted=flag, default_muted=flag)
    count = 0
    for sid in known_sessions():
        if not valid_session(sid):
            continue
        if flag:
            write_session(sid, True, op.get("source"))
            count += 1
        elif session_flag(sid) is not None:
            write_session(sid, None)
            count += 1
    listed: list[str] = []
    if flag:  # every room muted, so a person's hold lets nobody through (9.98.0)
        held = read_playback_state()
        if held.get("paused") and held.get("paused_by") == "user":
            listed = [str(r) for r in held.get("let_through") or []]
            if listed:
                write_playback_state(let_through=[])
    return {"sessions": count, "off_list": listed}


def _op_toggle_all(op: dict) -> dict:
    return {"muted": write_all(muted=not all_state()["muted"])["muted"]}


def _op_room(op: dict) -> dict:
    from claude_code_tts.roomvoice import set_room_voice_here

    room, on = op.get("room"), op.get("on")
    if not isinstance(room, str) or not room or on not in (True, False):
        raise ValueError("room needs room (a name) and on true or false")
    return {"found": set_room_voice_here(room, on, op.get("source"))}


def _op_let(op: dict) -> dict:
    from claude_code_tts.roomvoice import voice_on_for_here

    rooms = [str(r) for r in op.get("rooms") or [] if isinstance(r, str)]
    return {"turned_on": voice_on_for_here(rooms)}


def _op_off_list(op: dict) -> dict:
    from claude_code_tts.roomvoice import take_off_the_list_here

    return {"off_list": take_off_the_list_here([str(s) for s in op.get("sessions") or []])}


def _op_inherit(op: dict) -> dict:
    sid, src = str(op.get("session") or ""), str(op.get("from") or "")
    if not (valid_session(sid) and valid_session(src)):
        raise ValueError("inherit needs session and from (ids)")
    if entry(sid) is not None:
        return {"inherited": False}
    e = entry(src)
    if e is None:
        return {"inherited": False}
    atomic_write_json(MUTES_DIR / f"{sid}.json", {**e, "at": time.time()})
    return {"inherited": True}


OPS = {
    "session": _op_session,
    "all": _op_all,
    "toggle_all": _op_toggle_all,
    "room": _op_room,
    "let": _op_let,
    "off_list": _op_off_list,
    "inherit": _op_inherit,
}


def apply(op: dict, *, where: str = "here") -> dict:
    """Run one operation under the voice lock; its outcome. Never raises for a bad operation.

    Outcome: id, op, ok (applied), where ("here" or "daemon"), at, and result or reason.
    """
    op_id = str(op.get("id") or uuid.uuid4().hex)
    name = op.get("op")
    out: dict = {"id": op_id, "op": name, "ok": False, "where": where}
    fn = OPS.get(name) if isinstance(name, str) else None
    if fn is None:
        out["reason"] = f"not an operation this store accepts: {name!r}"
    else:
        try:
            with config_mod.voice_lock(LOCK_TIMEOUT_S):
                migrate_once()
                out["result"] = fn(op)
                out["ok"] = True
        except TimeoutError as e:
            out["reason"] = f"voice lock: {e}"
        except (ValueError, OSError) as e:
            out["reason"] = str(e)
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
    """Write an operation for the daemon to apply; its id."""
    if op.get("op") not in OPS:
        raise ValueError(f"not an operation this store accepts: {op.get('op')!r}")
    op_id = str(op.get("id") or uuid.uuid4().hex)
    atomic_write_json(OPS_DIR / f"{time.time():.6f}-{op_id}.json", {**op, "id": op_id, "queued_at": time.time()})
    return op_id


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
            return {
                "id": op_id, "op": op.get("op"), "ok": False, "queued": True, "where": "daemon",
                "reason": f"queued; the daemon has not applied it after {wait_s:g}s (is it running?)",
            }
        time.sleep(0.05)  # sleep-ok: polling for the daemon's outcome file


def apply_queued(log=None) -> list[dict]:
    """The daemon: apply every queued operation in order, write each outcome; the outcomes.

    Before each read of the speech queue and at start, so nothing plays past a mute asked for
    earlier. An id that already has an outcome (a retry) is not applied again. A lock held past
    its timeout leaves the operation queued for the next pass. Also migrates once, and prunes
    outcomes older than DONE_KEEP_S.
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
        out = apply(op, where="daemon") if op else {
            "id": op_id, "op": None, "ok": False, "where": "daemon", "at": time.time(),
            "reason": "unreadable operation file",
        }
        if not out["ok"] and str(out.get("reason", "")).startswith("voice lock:"):
            continue  # held by another writer: tried again on the next pass
        atomic_write_json(done_dir / f"{op_id}.json", out)
        path.unlink(missing_ok=True)
        outcomes.append(out)
        if log is not None:
            log(f"Voice op {out['op']} {op_id[:8]}: {'applied' if out['ok'] else 'not applied: ' + str(out.get('reason'))}")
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
