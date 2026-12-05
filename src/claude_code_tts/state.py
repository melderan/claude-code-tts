"""The daemon's state on disk: playback.json, heartbeat, pid, lock and the restart markers.

One module reads and writes these files, so every process that asks "is the daemon alive",
"is playback paused" or "what was playing when we stopped" gets the answer the daemon wrote,
and the in-process lock around playback.json covers every writer (play loop, mic watcher,
bridge). It imports only the standard library and config, so the CLI's status and pause
commands use it without loading the daemon. The hook shim's own liveness check stays in
audio.daemon_healthy: it resolves HOME on every call, which a shim started by Claude Code
needs and a module constant cannot give.

Moved out of daemon.py as the first cut of the 10.x plan (docs/redesign-10.md). Tests that
redirect these files patch the names here; daemon re-exports the functions but not the
paths, so a patch aimed at the old home fails loudly instead of doing nothing.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from io import TextIOWrapper
from pathlib import Path

from claude_code_tts import __version__
from claude_code_tts.config import TTS_CONFIG_DIR, atomic_write_json
from claude_code_tts.msgqueue import NOW_LANE

PID_FILE = TTS_CONFIG_DIR / "daemon.pid"
LOCK_FILE = TTS_CONFIG_DIR / "daemon.lock"
HEARTBEAT_FILE = TTS_CONFIG_DIR / "daemon.heartbeat"
PLAYBACK_STATE_FILE = TTS_CONFIG_DIR / "playback.json"
# The Mac's default sound output as the daemon last saw it. Its own file, not a playback.json
# field: that file is read-modify-written by the CLI from another process (hold, kraken), and
# a periodic writer there would race a hold on exactly the night the hold matters.
OUTPUT_DEVICE_FILE = TTS_CONFIG_DIR / "output-device.json"
# The control-protocol tag, not a release; write_release_marker records the release beside it.
VERSION_FILE = TTS_CONFIG_DIR / "daemon.version"
RESPAWN_MARKER = TTS_CONFIG_DIR / "daemon.respawn"
# The daemon's spoken store (spoken.py): one claim per queue message id, so a replayed or
# doubled message plays once. It lives in the daemon's state directory because that is where
# the daemon's files live and this module is their one reader and writer; on the daemon's
# machine it is local disk, which O_EXCL, rename and flock need. Hooks never claim here: in a
# sandbox this directory is a shared mount, so they claim in their own $TMPDIR. Anyone who can
# see the mount sees only sha256 file names and "<ttl> <token>" contents, never text.
SPOKEN_DIR = TTS_CONFIG_DIR / "spoken"

CONTROL_PROTOCOL = "control-v1"
# A heartbeat older than this is nobody's: the daemon refreshes it every second while
# playing and every poll while idle.
HEARTBEAT_MAX_AGE_S = 30.0
# A respawn marker older than this was left by a restart that never came back: a cold start.
RESPAWN_WINDOW_S = 30.0

_lock_fd: TextIOWrapper | None = None


# --- Lock File ---


def acquire_lock(lockpick: bool = False, log: Callable[[str, str], None] | None = None) -> bool:
    """Acquire exclusive lock to prevent duplicate daemons.

    `log(msg, level)` is the daemon's logger for the failure that is not another daemon
    holding the lock; without one that failure is only the False return.
    """
    global _lock_fd

    try:
        LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Opened without truncation: the file holds the running daemon's pid, and a second
        # daemon that fails to take the lock must not blank it (see lock_pid).
        _lock_fd = os.fdopen(os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644), "r+")

        if lockpick:
            try:
                fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                old_pid = daemon_pid()
                if old_pid is not None:
                    try:
                        os.kill(old_pid, signal.SIGTERM)
                        time.sleep(1)
                    except ProcessLookupError:
                        pass
                fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        _lock_fd.seek(0)
        _lock_fd.truncate()
        _lock_fd.write(str(os.getpid()))
        _lock_fd.flush()
        return True

    except BlockingIOError:
        if _lock_fd:
            _lock_fd.close()
            _lock_fd = None
        return False
    except Exception as e:
        if log is not None:
            log(f"Lock acquisition failed: {e}", "ERROR")
        if _lock_fd:
            _lock_fd.close()
            _lock_fd = None
        return False


def release_lock() -> None:
    """Release the daemon lock, blanking the pid written into it first.

    The file itself stays (removing a flock file races a daemon that has just opened it), but
    a released lock no longer names a pid: after a reboot that pid belongs to someone else
    (2026-11-04, see pid_is_daemon).
    """
    global _lock_fd
    if _lock_fd:
        try:
            _lock_fd.seek(0)
            _lock_fd.truncate()
            _lock_fd.flush()
        except Exception:
            pass
        try:
            fcntl.flock(_lock_fd, fcntl.LOCK_UN)
            _lock_fd.close()
        except Exception:
            pass
        _lock_fd = None


# --- Pid and heartbeat ---


def _write_text_atomic(path: Path, text: str) -> None:
    """Write a small text file whole: a temp file in the same directory, then rename.

    Path.write_text truncates first and writes second, so a reader in between sees an empty
    file; a status probe reading the heartbeat through a shared mount saw exactly that
    (2026-10-08, "daemon.heartbeat empty"). Every marker file the daemon writes goes this way.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def write_pid() -> None:
    """Record this process as the daemon."""
    _write_text_atomic(PID_FILE, str(os.getpid()))


def ensure_pid_file() -> bool:
    """Write the pid file again if it is gone; True when it had to. Called by the daemon loop.

    A status check in a sandbox sharing the directory cannot see the host's pid; before 9.49.3
    it removed the pid file when the heartbeat happened to read empty, and status said "not
    running" about a daemon that was speaking.
    """
    if PID_FILE.exists():
        return False
    write_pid()
    return True


def clear_pid() -> None:
    """Forget the daemon pid; missing is fine."""
    PID_FILE.unlink(missing_ok=True)


def clear_own_pid() -> None:
    """Remove the pid file if it names this process; the daemon does this on a graceful stop.

    Through 9.85.0 a daemon run by launchd or systemd (`daemon foreground`, no atexit) left
    its pid behind on every stop, and after a reboot that pid was another process: the next
    start said "Background daemon is running (PID: 927)" and quit (2026-11-04, twice by
    then). A pid file naming another process is a takeover's (--lockpick) and stays.
    """
    if _pid_in(PID_FILE) == os.getpid():
        PID_FILE.unlink(missing_ok=True)


def _pid_in(path: Path) -> int | None:
    """The pid a marker file holds, or None when the file is missing, empty or not a number."""
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def lock_pid() -> int | None:
    """The pid the lock holder wrote into daemon.lock, or None.

    The second place the daemon's pid is written. The pid file alone was not enough: a
    9.49.1 daemon lost its pid file to a status check from a sandbox, and `daemon restart`
    then crashed on the missing pid for a day and a half while the heartbeat said the daemon
    was fine (2026-10-09, 9.51.1). The lock file cannot be removed by that path, and the
    daemon holds it open for its whole life.
    """
    return _pid_in(LOCK_FILE)


def daemon_pid() -> int | None:
    """The daemon's pid as far as the files say: the pid file, else the lock file."""
    pid = _pid_in(PID_FILE)
    return pid if pid is not None else lock_pid()


def pid_alive(pid: int) -> bool:
    """True when a process with this pid exists and is visible to us."""
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# Every daemon's command line names the program and a daemon verb. The program is the
# installed `claude-tts` entry point (launchd and systemd run `<bin>/claude-tts daemon
# foreground`; `daemon start` and `daemon restart` fork the daemon from themselves, so the
# child keeps that line) or the module (`python -m claude_code_tts.cli daemon foreground`, the
# in-place re-exec after a control restart). A hook's `claude-tts speak` or a `daemon status`
# has the program and not the verb.
_DAEMON_PROGRAM_WORDS = ("claude-tts", "claude_code_tts")
_DAEMON_VERB_RE = re.compile(r"(?:^|\s)daemon\s+(?:start|restart|foreground)(?:\s|$)")


def pid_is_daemon(pid: int) -> bool | None:
    """Whether this live pid is another process's claude-tts daemon; None when unknown.

    os.kill(pid, 0) only says that some process holds the pid. After a reboot the pid a
    stopped daemon left behind is reused (927 and 851 on JMO's Mac, 2026-11-04), so a live
    pid with no heartbeat is not evidence of a daemon. This asks ps instead of trying the
    flock: a probe that takes the lock, however briefly, can make a starting daemon's
    non-blocking acquire_lock fail. None (no ps, a timeout, no line) keeps the old answer.

    This process and its parent are never another daemon. launchd starts the same jobs in
    the same order on every boot, so the new `daemon foreground` can draw the old daemon's
    pid, and it would then find itself in the stale file (Haley, 2026-11-04).
    """
    if pid in (os.getpid(), os.getppid()):
        return False
    try:
        out = subprocess.run(
            # -ww: the whole line. Without it procps cuts the line at $COLUMNS (80 on a CI
            # runner), and the daemon verb comes after a long interpreter path (9.86.1).
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    command = out.stdout.strip()
    if not command:
        return None
    return any(word in command for word in _DAEMON_PROGRAM_WORDS) and bool(_DAEMON_VERB_RE.search(command))


# The loop passes every 100 ms and readers accept a heartbeat up to HEARTBEAT_MAX_AGE_S old, so
# one write a second says the same thing for a tenth of the disk work (a temp file and a rename
# each). The loop's other per-pass file work rides on the same cadence (see ensure_pid_file).
HEARTBEAT_EVERY_S = 1.0
_LAST_HEARTBEAT = 0.0


def write_heartbeat(force: bool = False) -> bool:
    """Touch the heartbeat file so hooks know we're alive; True when it was written this call.

    Writes at most once per HEARTBEAT_EVERY_S unless force is set (the daemon's first pass, a
    test that needs every write). Written whole, so a reader never sees it empty.
    """
    global _LAST_HEARTBEAT
    now = time.monotonic()
    if not force and now - _LAST_HEARTBEAT < HEARTBEAT_EVERY_S:
        return False
    try:
        _write_text_atomic(HEARTBEAT_FILE, str(time.time()))
    except Exception:
        return False
    _LAST_HEARTBEAT = now
    return True


def clear_heartbeat() -> None:
    """Stop claiming to be alive; the daemon does this on its way out."""
    HEARTBEAT_FILE.unlink(missing_ok=True)


def heartbeat_age() -> float | None:
    """Seconds since the daemon last touched the heartbeat; None when the file is missing or
    cannot be read as a number (a shared mount mid-write, a bad disk), which is not the same as old."""
    try:
        return time.time() - float(HEARTBEAT_FILE.read_text().strip())
    except (OSError, ValueError):
        return None


def heartbeat_fresh() -> bool:
    """True when a daemon touched the heartbeat within HEARTBEAT_MAX_AGE_S."""
    age = heartbeat_age()
    return age is not None and age <= HEARTBEAT_MAX_AGE_S


def is_daemon_running() -> tuple[bool, int | None]:
    """Check if daemon is running. Returns (is_running, pid).

    A fresh heartbeat is the daemon, pid file or not: a sandbox sharing this directory cannot
    see the host's pid, and the pid file can be missing for a moment. A pid this process cannot
    see is forgotten (the pid file removed) only when the heartbeat is readable and old, or
    there is none: a heartbeat that cannot be read right now says nothing about the daemon
    (2026-10-08: one empty read through a shared mount deleted a speaking daemon's pid file).
    """
    pid = _pid_in(PID_FILE)
    age = heartbeat_age()
    if age is not None and age <= HEARTBEAT_MAX_AGE_S:
        if pid is None:
            # The pid file is gone but the daemon is alive: the lock file names it, when
            # that pid is one this process can see (a sandbox cannot see the host's).
            held = lock_pid()
            if held is not None and pid_alive(held):
                pid = held
        return True, pid
    heartbeat_says_dead = age is not None or not HEARTBEAT_FILE.exists()
    if pid is None:
        if PID_FILE.exists() and heartbeat_says_dead:
            PID_FILE.unlink(missing_ok=True)  # unreadable pid, and the heartbeat agrees nobody is here
        return False, None
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        if heartbeat_says_dead:
            PID_FILE.unlink(missing_ok=True)
        return False, None
    if heartbeat_says_dead and pid_is_daemon(pid) is False:
        # Alive, but not a daemon: a reused pid from before a reboot. Nobody is here.
        PID_FILE.unlink(missing_ok=True)
        return False, None
    return True, pid


# --- Restart markers ---


def write_protocol_marker() -> None:
    """Say which control protocol this daemon speaks."""
    _write_text_atomic(VERSION_FILE, CONTROL_PROTOCOL)


def write_release_marker() -> Path:
    """Record which release this daemon is, next to the protocol marker.

    daemon.version holds the control-protocol tag ("control-v1"), not a release,
    so `just up --if-changed` compared 9.x against it and never skipped. The
    release goes in daemon.release, derived from VERSION_FILE so tests that
    redirect one redirect both.
    """
    path = VERSION_FILE.with_name("daemon.release")
    _write_text_atomic(path, __version__)
    return path


def daemon_release() -> str | None:
    """The release the running daemon wrote at start (daemon.release), None when unknown."""
    try:
        text = VERSION_FILE.with_name("daemon.release").read_text().strip()
    except OSError:
        return None
    return text or None


def release_at_least(release: str | None, floor: str) -> bool:
    """Whether a release string ("9.49.0") is floor or newer; an unknown release is not."""
    if not release:
        return False
    try:
        have = tuple(int(p) for p in release.split(".")[:3])
        want = tuple(int(p) for p in floor.split(".")[:3])
    except ValueError:
        return False
    return have >= want


def write_output_device(device: dict | None) -> None:
    """Record the default output device ({"name", "transport"}) with a checked_at stamp; None removes the file."""
    if isinstance(device, dict) and device.get("name"):
        atomic_write_json(
            OUTPUT_DEVICE_FILE,
            {"name": str(device["name"]), "transport": str(device.get("transport") or ""), "checked_at": time.time()},
        )
    else:
        OUTPUT_DEVICE_FILE.unlink(missing_ok=True)


def read_output_device() -> dict | None:
    """The recorded output device, or None when there is none or the file is unreadable."""
    try:
        data = json.loads(OUTPUT_DEVICE_FILE.read_text("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("name"):
        return None
    return data


def write_respawn_marker() -> None:
    """Tell the next daemon that this exit is a controlled restart, not a crash."""
    _write_text_atomic(RESPAWN_MARKER, str(time.time()))


def take_respawn_marker() -> bool:
    """True when a recent respawn marker exists; the marker is consumed either way.

    A recent marker means a controlled restart (upgrade, config reload) and the
    interrupted message may resume. Missing or old means a cold start (reboot,
    crash, manual start) and whatever the state file remembers is history.
    """
    is_respawn = False
    if RESPAWN_MARKER.exists():
        try:
            marker_age = time.time() - float(RESPAWN_MARKER.read_text().strip())
            is_respawn = marker_age < RESPAWN_WINDOW_S
        except (ValueError, OSError):
            pass
        RESPAWN_MARKER.unlink(missing_ok=True)
    return is_respawn


# --- Playback State (pause/resume) ---


def read_playback_state() -> dict:
    """Read current playback state; the default when the file is missing or unreadable."""
    try:
        return json.loads(PLAYBACK_STATE_FILE.read_text("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
        return {"paused": False, "audio_pid": None, "current_message": None}


# One writer at a time inside this process: the play loop, the mic watcher and the bridge
# all update the state, and a read-modify-write from two threads loses one of the updates.
# Another process (the CLI's pause toggle) still races the daemon; its writes are one flag.
_PLAYBACK_STATE_LOCK = threading.Lock()


UNSET = object()


def write_playback_state(
    audio_pid: int | None | object = UNSET,
    paused: bool | None = None,
    paused_by: str | None | object = UNSET,
    current_message: dict | None | object = UNSET,
    let_through: list[str] | None | object = UNSET,
    mic_held: bool | None = None,
    preempted_message: dict | None | object = UNSET,
    stop_read: str | None | object = UNSET,
    meeting: list[str] | None | object = UNSET,
    paused_from: dict | None | object = UNSET,
) -> None:
    """Update playback state atomically.

    paused_by tracks who paused: "user" (manual toggle) or "mic" (mic watcher).
    This prevents mic-unpause from overriding a manual pause. let_through is the
    list of rooms a person's hold lets play (see may_play); mic_held marks a
    recording that began under a person's hold, so those rooms wait for it too.
    A release (paused=False) clears both. preempted_message is a message a "now"
    block cut off, kept here (not in current_message, which the now block takes)
    until the now blocks have played and it resumes. stop_read is the job id of a read
    a person asked to stop from outside the daemon (stop_read()); the daemon clears it.
    meeting is the apps that have the microphone during a call (meeting.py), a hold of its
    own beside paused: a release leaves it, and only the meeting watch ends it.
    paused_from is who wrote a person's pause (pause_source()); a release, or a pause by
    anyone else written without one, clears it.
    """
    with _PLAYBACK_STATE_LOCK:
        _write_playback_state_locked(
            audio_pid, paused, paused_by, current_message, let_through, mic_held, preempted_message, stop_read,
            meeting, paused_from,
        )


def _write_playback_state_locked(
    audio_pid: int | None | object,
    paused: bool | None,
    paused_by: str | None | object,
    current_message: dict | None | object,
    let_through: list[str] | None | object = UNSET,
    mic_held: bool | None = None,
    preempted_message: dict | None | object = UNSET,
    stop_read: str | None | object = UNSET,
    meeting: list[str] | None | object = UNSET,
    paused_from: dict | None | object = UNSET,
) -> None:
    state = read_playback_state()
    if audio_pid is not UNSET:
        state["audio_pid"] = audio_pid
    if paused is not None:
        # paused_since is the moment the hold began, kept across every later write
        # (updated_at moves on each); a restart reads the hold's true age from it.
        if paused and not state.get("paused"):
            state["paused_since"] = time.time()
            state["let_through_at"] = time.time()
        elif not paused:
            state.pop("paused_since", None)
            if "let_through" in state:
                state["let_through_at"] = time.time()
            state.pop("let_through", None)
            state.pop("mic_held", None)
            state.pop("mic_held_since", None)
            state.pop("paused_from", None)
        state["paused"] = paused
    if paused_by is not UNSET:
        if state.get("paused") and state.get("paused_by") == "mic" and paused_by == "user" and paused is not False:
            # A person's pause over a mic hold: the recording is still open, so it becomes the
            # recording flag under their hold, started when the mic hold began (the cap's clock).
            # Through 9.92.2 a plain pause dropped it: a later `hold --let`, a click or a summon
            # then took the dictation for over and spoke into it, and the cap never saw it.
            state["mic_held"] = True
            state["mic_held_since"] = state.get("paused_since") or time.time()
        state["paused_by"] = paused_by
        if paused_by != "user" and paused_from is UNSET:
            state.pop("paused_from", None)
    if isinstance(paused_from, dict) and state.get("paused"):
        state["paused_from"] = paused_from
    elif paused_from is None:
        state.pop("paused_from", None)
    if let_through is not UNSET:
        rooms = [str(r) for r in let_through] if isinstance(let_through, list) else []
        # When the list was last written, by anyone: a mute operation replayed after a crash moves
        # the list only if nobody wrote it since its plan (mutes.py, codex-tts 849f).
        state["let_through_at"] = time.time()
        if rooms:
            state["let_through"] = rooms
        else:
            state.pop("let_through", None)
    if mic_held is not None:
        # mic_held_since is when the recording began, as paused_since is for a mic hold: the
        # daemon's loop may be synthesizing then and only see it seconds later.
        if mic_held:
            if not state.get("mic_held"):
                state["mic_held_since"] = time.time()
            state["mic_held"] = True
        else:
            state.pop("mic_held", None)
            state.pop("mic_held_since", None)
    if current_message is not UNSET:
        state["current_message"] = current_message
    if preempted_message is not UNSET:
        if preempted_message:
            state["preempted_message"] = preempted_message
        else:
            state.pop("preempted_message", None)
    if stop_read is not UNSET:
        if stop_read:
            state["stop_read"] = stop_read
        else:
            state.pop("stop_read", None)
    if meeting is not UNSET:
        apps = [str(a) for a in meeting] if isinstance(meeting, list) else []
        if apps:
            # since is when the call took the microphone, kept while the apps change.
            before = state.get("meeting")
            since = before.get("since") if isinstance(before, dict) else None
            state["meeting"] = {"apps": apps, "since": since if isinstance(since, (int, float)) else time.time()}
        else:
            state.pop("meeting", None)
    state["updated_at"] = time.time()
    atomic_write_json(PLAYBACK_STATE_FILE, state)


PAUSE_SOURCE_PARENTS = 3


def _ps_row(pid: int) -> tuple[int, str] | None:
    """(its parent's pid, its command name) for a process, from ps; None when ps cannot say."""
    try:
        out = subprocess.run(
            ["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=1.0, check=False
        ).stdout.strip()
        ppid, _, comm = out.partition(" ")
        return int(ppid), os.path.basename(comm.strip())
    except Exception:  # noqa: BLE001  the trace of a pause must never stop the pause
        return None


def pause_source(what: str, process: bool = True) -> dict:
    """Who is writing a person's pause, kept in playback.json as paused_from.

    A "user" pause can come from any process that runs `claude-tts pause` or `hold`: a
    hotkey on the Mac, a room's shell through the mount, a Joy-Con map. Through 9.82.1 none
    left a trace, and on 2026-10-27 a pause no one remembered writing kept JMO pressing
    Resume after every recording. Now the daemon's "Paused by user" line, the mic watcher's
    "staying paused" line and `claude-tts status` name the command, its pid and the chain
    of processes above it (a hotkey app, a shell under Claude), the host and the session.
    process=False leaves the pids out, for a writer inside the daemon (the bridge).
    """
    src: dict = {"what": what, "host": socket.gethostname(), "at": time.time()}
    if process:
        src["pid"] = os.getpid()
        chain: list[str] = []
        pid = os.getppid()
        while pid > 1 and len(chain) < PAUSE_SOURCE_PARENTS:
            row = _ps_row(pid)
            if row is None:
                break
            pid, name = row
            chain.append(name)
        if chain:
            src["parents"] = chain
    session = os.environ.get("CLAUDE_TTS_SESSION", "")
    if session:
        src["session"] = session
    return src


def describe_pause_source(src: object) -> str:
    """The words for paused_from: "claude-tts pause, pid 42 under bash < claude, on mac, at 19:52:07Z"."""
    if not isinstance(src, dict) or not src.get("what"):
        return ""
    parts = [str(src["what"])]
    if src.get("pid"):
        under = " < ".join(str(p) for p in (src.get("parents") or []))
        parts.append(f"pid {src['pid']}" + (f" under {under}" if under else ""))
    if src.get("host"):
        parts.append(f"on {src['host']}")
    if src.get("session"):
        parts.append(f"session {src['session']}")
    at = src.get("at")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        parts.append("at " + time.strftime("%H:%M:%SZ", time.gmtime(at)))
    return ", ".join(parts)


def describe_mute_source(src: object, now: float | None = None) -> str:
    """The words for a session's muted_from: "claude-tts mute, pid 42 under bash, on mac, since 11:40:09Z 12-01 (6h12m ago)".

    The writer as describe_pause_source names it, then the time with its date and age: a mute
    can stand for days, where a pause is minutes old. "" for no record (a mute older than 9.97.0).
    """
    if not isinstance(src, dict) or not src.get("what"):
        return ""
    words = describe_pause_source({k: v for k, v in src.items() if k != "at"})
    at = src.get("at")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        age = max(0, int((time.time() if now is None else now) - at))
        days, rest = divmod(age, 86400)
        hours, rest = divmod(rest, 3600)
        ago = f"{days}d{hours}h" if days else f"{hours}h{rest // 60}m" if hours else f"{rest // 60}m{rest % 60}s"
        words += ", since " + time.strftime("%H:%M:%SZ %m-%d", time.gmtime(at)) + f" ({ago} ago)"
    return words


def set_paused(paused: bool, by: str = "user", source: dict | None = None) -> dict:
    """Hold or release the whole queue, the way the pause hotkey does.

    Only the flag is written. The play loop polls it every 50 ms and stops the
    player itself, treating the stop as a pause (rewind, replay on resume), so
    nothing here needs to know a pid. A release clears paused_by, so a person
    resuming from a page wins over a mic hold exactly as `claude-tts pause` does.
    source (pause_source()) names the writer of a pause. Returns the state as written.
    """
    if paused:
        write_playback_state(paused=True, paused_by=by, paused_from=source if source else UNSET)
    else:
        write_playback_state(paused=False, paused_by=None)
    return read_playback_state()


def set_meeting(apps: list[str] | None) -> None:
    """Hold every voice while these apps have the microphone; None or [] ends the meeting hold."""
    write_playback_state(meeting=list(apps or []))


def in_meeting(state: dict) -> bool:
    """Whether a call holds every voice (meeting.py): nothing plays, whatever else the state says."""
    meeting = state.get("meeting")
    return isinstance(meeting, dict) and bool(meeting.get("apps"))


def held(state: dict) -> bool:
    """Whether anything holds the queue: a pause of any kind, or a meeting."""
    return bool(state.get("paused")) or in_meeting(state)


# --- The selective hold (JMO 2026-10-02): hold everyone, let named rooms through ---


def room_tag(session_id: str) -> str:
    """The room a session id names: the part after the last "--", minus a leading "claude-code-".

    alice--claude--claude-code-tts is the tts room, alice--claude--notes is notes,
    bob--claude--k8s is k8s; a plain id is its own tag. This is the key a
    person uses for a friend, in the CLI and on a page.
    """
    tag = session_id.rsplit("--", 1)[-1]
    return tag.removeprefix("claude-code-") or tag


def house_tag(session_id: str) -> str:
    """The house a session id names: the segment before the room in owner--house--room.

    alice--claude--claude-code-tts is in the claude house; an id with fewer than three
    segments names no house and gets "".
    """
    parts = session_id.split("--")
    return parts[-2] if len(parts) >= 3 else ""


def lets_through(session_id: str, let_through: list[str] | None) -> bool:
    """True when the let-through list names this session: by full id, room tag or last segment."""
    if not let_through:
        return False
    last = session_id.rsplit("--", 1)[-1]
    tag = room_tag(session_id)
    return any(entry in (session_id, tag, last) for entry in let_through)


def summon_allowed(session_id: str, summon_from: object) -> bool:
    """Whether a room may summon: config `summon_from` lists the rooms, named as `hold --let` names them.

    Missing or empty, any room may (the behaviour before 9.91.0); a list names the only ones.
    """
    if not isinstance(summon_from, list) or not summon_from:
        return True
    return lets_through(session_id, [str(r) for r in summon_from])


def may_play(state: dict, session_id: str, lane: str = "", queued_at: object = None, *, summon: bool = False) -> bool:
    """Whether a message from session_id may play under this state.

    Not paused: yes. A mic hold (paused_by "mic"), or a recording under a person's hold
    (mic_held): nobody, the person is speaking. A person's hold: the rooms let through, and
    a "now" block queued after the hold began (a click is the person asking; JMO, D112 B).
    A hold that began after the click holds it, and the pause hotkey pressed during a read
    that plays through stops that read (click_read_through_hold, stop_read). A meeting:
    nobody, not even a room let through, since a recorder in the call takes the system audio
    as well as the microphone; only a now block clicked after the call began, which is the
    person choosing to be heard in it. A summon (`claude-tts summon`: a now block a room
    wrote, not the person) plays through a person's hold like a click, never through a call,
    so a room calling for help does not shout into someone's meeting.
    """
    if in_meeting(state):
        return lane == NOW_LANE and not summon and _queued_after(state["meeting"].get("since"), queued_at)
    if not state.get("paused"):
        return True
    if state.get("paused_by") != "user" or state.get("mic_held"):
        return False
    if lane == NOW_LANE and _queued_after_hold(state, queued_at):
        return True
    return lets_through(session_id, state.get("let_through"))


def _queued_after_hold(state: dict, queued_at: object) -> bool:
    return _queued_after(state.get("paused_since"), queued_at)


def _queued_after(since: object, queued_at: object) -> bool:
    return (
        isinstance(since, (int, float))
        and isinstance(queued_at, (int, float))
        and not isinstance(queued_at, bool)
        and queued_at > since
    )


def click_read_through_hold(state: dict) -> str | None:
    """The job id of a click playing through a person's hold, else None.

    The read the pause hotkey stops in place of releasing everyone: a now block on deck
    (current_message, written before synthesis) that the hold lets play only because it
    was clicked after the hold began.
    """
    current = state.get("current_message")
    if not isinstance(current, dict) or str(current.get("lane") or "") != NOW_LANE or not current.get("id"):
        return None
    if not (state.get("paused") and state.get("paused_by") == "user"):
        return None
    if not may_play(
        state, str(current.get("session_id", "")), NOW_LANE, current.get("timestamp"), summon=bool(current.get("summon"))
    ):
        return None
    return str(current["id"])


def stop_read(job_id: str) -> None:
    """Ask the daemon to cancel the read with this job id; the hold stays as it is.

    Written to playback.json so a process outside the daemon (the hotkey's `claude-tts
    pause`) can reach it; the play loop takes it on its next poll, the way a page's /stop
    cancels its own read.
    """
    write_playback_state(stop_read=job_id)


def hold(let: list[str] | None = None, source: dict | None = None) -> dict:
    """A person's hold on everyone, letting the rooms in `let` play on; the state as written.

    Replaces the let-through list. A recording in progress (a mic hold, or mic_held already)
    stays a recording: the rooms let through wait for Handy's stop like everyone else.
    source (pause_source()) names the writer.
    """
    before = read_playback_state()
    recording = bool(before.get("paused") and before.get("paused_by") == "mic") or bool(before.get("mic_held"))
    write_playback_state(
        paused=True, paused_by="user", let_through=list(let or []), mic_held=recording,
        paused_from=source if source else UNSET,
    )
    return read_playback_state()


def let_rooms(rooms: list[str], source: dict | None = None) -> dict:
    """Add rooms to the let-through list of the current hold; holds everyone first if not held."""
    before = read_playback_state()
    if not (before.get("paused") and before.get("paused_by") == "user"):
        return hold(rooms, source)
    current = list(before.get("let_through") or [])
    merged = current + [r for r in rooms if r not in current]
    write_playback_state(let_through=merged)
    return read_playback_state()


def release() -> dict:
    """Release the kraken: everyone speaks again. Clears the hold, the list and the mic flag."""
    return set_paused(False)


def clear_current_message() -> None:
    """Clear the current message (called after successful playback)."""
    write_playback_state(current_message=None)


def get_interrupted_message() -> dict | None:
    """Get the interrupted message if any, and clear it."""
    state = read_playback_state()
    msg = state.get("current_message")
    if msg:
        write_playback_state(current_message=None)
    return msg
