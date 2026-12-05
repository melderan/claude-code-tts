"""Configuration loading and session management for Claude Code TTS.

Replaces all jq-based config loading from tts-lib.sh with native Python.
Handles the session resolution chain: session.d file > project_personas > global config.
"""

import fcntl
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from claude_code_tts import __version__
from claude_code_tts.session import get_session_id

# Everything under ~/.claude-tts is live daemon state, and in a sandbox that directory is the
# host's, bind-mounted: a test that writes there pauses a real person's voice (2026-09-30, a
# repro outside tests/ ran with the real HOME and held the queue for half an hour). tests/conftest
# points HOME at a throwaway directory with this prefix; any other pytest import refuses to run.
# `just playpen <cmd>` does the same for ad-hoc scripts. CLAUDE_TTS_ALLOW_REAL_HOME=1 opts out.
PLAYPEN_HOME_PREFIX = "claude-tts-test-home-"
if (
    "pytest" in sys.modules
    and PLAYPEN_HOME_PREFIX not in str(Path.home())
    and not os.environ.get("CLAUDE_TTS_ALLOW_REAL_HOME")
):
    raise RuntimeError(
        f"claude_code_tts imported under pytest with HOME={Path.home()}: tests must run in a "
        f"playpen (HOME under a {PLAYPEN_HOME_PREFIX}* directory, see tests/conftest.py or "
        "`just playpen`), or set CLAUDE_TTS_ALLOW_REAL_HOME=1 on purpose"
    )

logger = logging.getLogger("claude-tts")

# --- Paths ---

HOME = Path.home()
TTS_CONFIG_DIR = HOME / ".claude-tts"
TTS_CONFIG_FILE = TTS_CONFIG_DIR / "config.json"
TTS_SESSIONS_DIR = TTS_CONFIG_DIR / "sessions.d"
# One small file per session saying what it sounds like, resolved; for readers that must not
# shell out (a status line). Contract: docs/voice-card.md.
VOICE_CARDS_DIR = TTS_CONFIG_DIR / "voice.d"
# A name one Claude session says instead of its room's, and its own mute, keyed by Claude Code's
# own session id (`claude-tts name|mute|unmute --here|--session ID`): two sessions awake in one
# room sound like two friends, and one can be quiet while the other speaks.
CLAUDE_NAMES_DIR = TTS_CONFIG_DIR / "names"
VOICES_DIR = HOME / ".local" / "share" / "piper-voices"
# The Piper voice every install ships with; personas fall back to it when
# their own model is missing on the machine that runs the daemon.
DEFAULT_VOICE = "en_US-hfc_male-medium"
SHERPA_VENV_DIR = TTS_CONFIG_DIR / "venvs" / "sherpa"
SHERPA_MODELS_DIR = TTS_CONFIG_DIR / "sherpa-models"
MLX_VENV_DIR = TTS_CONFIG_DIR / "venvs" / "mlx"


def hf_cache_dir() -> Path:
    """Where huggingface_hub keeps models: HF_HUB_CACHE, else HF_HOME/hub, else $XDG_CACHE_HOME/huggingface/hub.

    A launchd daemon does not see variables set in a shell rc, so if any of
    these are set for the shell only, `mlx pull` and the daemon's worker use
    different caches and the first message downloads again.
    """
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"]).expanduser()
    if os.environ.get("HF_HOME"):
        return Path(os.environ["HF_HOME"]).expanduser() / "hub"
    if os.environ.get("XDG_CACHE_HOME"):
        return Path(os.environ["XDG_CACHE_HOME"]).expanduser() / "huggingface" / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def hf_model_cached(repo: str) -> bool:
    """True when the Hugging Face cache holds a snapshot of `repo`."""
    snapshots = hf_cache_dir() / f"models--{repo.replace('/', '--')}" / "snapshots"
    return snapshots.is_dir() and any(snapshots.iterdir())


PROJECTS_DIR = HOME / ".claude" / "projects"
# The hook-side log lives next to the daemon log so it survives a sandbox
# rebuild and is visible from every machine that shares ~/.claude-tts.
# Before v9.10.0 it was /tmp/claude_tts_debug.log, which vanished with the
# sandbox that wrote it, taking the evidence of dropped speech with it.
DEBUG_LOG = Path(os.environ.get("CLAUDE_TTS_DEBUG_LOG", str(TTS_CONFIG_DIR / "debug.log")))
DEBUG_LOG_MAX_BYTES = 5 * 1024 * 1024

# --- Debug logging ---

_DEBUG_TAG = f"{os.uname().nodename.split('.')[0]}:{os.getpid()}"


def debug(msg: str) -> None:
    """Append a timestamped debug line to the TTS debug log.

    Each line carries the writer's hostname and pid so that several sandboxes
    (and several async hooks in one sandbox) sharing the file can be told apart.
    """
    try:
        try:
            if DEBUG_LOG.stat().st_size > DEBUG_LOG_MAX_BYTES:
                DEBUG_LOG.replace(DEBUG_LOG.with_suffix(".log.1"))
        except OSError:
            pass
        DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(DEBUG_LOG, "a") as f:
            f.write(f"[{time.strftime('%H:%M:%S')} {_DEBUG_TAG}] {msg}\n")
    except OSError:
        pass


# --- Data classes ---


@dataclass
class TTSConfig:
    """Merged TTS configuration (session + persona + global)."""

    mode: str = "direct"
    muted: bool = False
    intermediate: bool = True
    speed: float = 2.0
    speed_method: str = ""
    voice: str = "en_US-hfc_male-medium"
    # The speaker id in a multi-speaker Piper model (vctk 109, libritts_r 904); -1 = the model's own.
    speaker_piper: int = -1
    voice_kokoro: str = ""
    voice_kokoro_blend: str = ""
    # Sherpa-onnx backend (additive, opt-in per persona).
    # voice_sherpa is a model identifier under SHERPA_MODELS_DIR (e.g. "vctk-vits"
    # or "libritts-vits"). speaker_sherpa is the per-model speaker ID for
    # multi-speaker models; -1 means "use the model's default".
    voice_sherpa: str = ""
    speaker_sherpa: int = -1
    # mlx-audio backend (additive, opt-in per persona, Apple silicon only).
    # voice_mlx is a Hugging Face model id ("mlx-community/Kokoro-82M-bf16"),
    # speaker_mlx that model's voice preset ("af_heart"), lang_mlx its language
    # code when it takes one (Kokoro: "a" American English, "b" British).
    voice_mlx: str = ""
    speaker_mlx: str = ""
    lang_mlx: str = ""
    pitch_filter: str = ""  # ffmpeg -af filter applied after synthesis (e.g. for pitch shift)
    max_chars: int = 10000
    active_persona: str = "claude-prime"
    # The persona says "placeholder": true: a voice given so the room is told apart, not yet chosen.
    placeholder: bool = False
    session_id: str = ""
    project_name: str = ""
    # The name this session gave itself (`claude-tts name`), spoken when it takes the floor.
    name: str = ""
    # Set by the hook path only (queue fields hook_started and claude_session_id): when the
    # hook started, before any wait, and Claude Code's own session id from the hook input.
    hook_started: float = 0.0
    claude_session_id: str = ""
    # Set by the hook path only: the id of this utterance's line in the voice ledger, carried
    # into the queue message so the daemon's outcome joins back to the words (ledger.py).
    message_id: str = ""
    default_muted: bool = False
    global_muted: bool = False
    # Raw dicts for commands that need more detail
    raw_config: dict = field(default_factory=dict, repr=False)
    raw_session: dict = field(default_factory=dict, repr=False)

    @property
    def voice_path(self) -> Path:
        """Resolved .onnx path for the Piper voice."""
        return VOICES_DIR / f"{self.voice}.onnx"


# --- Config file I/O ---


def atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON atomically: a temp file of its own in the same directory, then rename.

    The temp name is unique per call. A fixed `<name>.tmp` let two writers (the daemon's
    play loop and its mic thread, or the daemon and the CLI) open the same file and leave
    a corrupt state behind; measured at 375 failures in 1200 concurrent writes.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def load_raw_config() -> dict:
    """Load config.json as a raw dict. Returns empty dict if missing."""
    if TTS_CONFIG_FILE.exists():
        try:
            with open(TTS_CONFIG_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            debug(f"Failed to read config: {e}")
    return {}


def save_raw_config(config: dict) -> None:
    """Write config.json atomically."""
    atomic_write_json(TTS_CONFIG_FILE, config)


# --- Session file helpers ---


def session_file(session_id: str) -> Path:
    """Return the path to a session's JSON file in sessions.d/."""
    return TTS_SESSIONS_DIR / f"{session_id}.json"


def session_read(session_id: str) -> dict:
    """Read a session file. Returns empty dict if missing."""
    sf = session_file(session_id)
    if sf.exists():
        try:
            with open(sf) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def session_muted(session_id: str, raw: dict) -> bool:
    """A session's mute as load_config resolves it, read only: no voice card is written.

    Its own flag, else the global mute, else default_muted for a session with no file. For a
    speaker no hook gates, such as the daemon's TLDL reel, so `mute --all` silences it too.
    """
    flag = session_read(session_id).get("muted")
    if flag is not None:
        return bool(flag)
    if raw.get("muted"):
        return True
    return bool(raw.get("default_muted")) and not session_file(session_id).exists()


def session_set(session_id: str, key: str, value: object) -> None:
    """Set a key=value in a session file (creates file and dir if needed); refreshes the voice card."""
    sf = session_file(session_id)
    existing = session_read(session_id)
    existing[key] = value
    atomic_write_json(sf, existing)
    load_config(session_id)  # writes the card from the new state


VOICE_LOCK_FILE = TTS_CONFIG_DIR / "voice.lock"
VOICE_LOCK_TIMEOUT_S = 5.0
_voice_rlock = threading.RLock()
_voice_depth = threading.local()


@contextmanager
def voice_lock(timeout_s: float = VOICE_LOCK_TIMEOUT_S) -> Generator[None]:
    """One writer at a time for every room's voice: the session mutes and the hold's let-through list.

    A flock on ~/.claude-tts/voice.lock, so the CLI's mutes and the bridge's compare-and-write
    (POST /pause let with let_rev) exclude each other across processes on the daemon's machine
    (codex-tts, 12-05: a mute landing between the bridge's check and its write). Reentrant in one
    thread: the bridge holds it while the room switch it calls takes it again. A holder that does
    not let go within timeout_s raises TimeoutError; nothing is written then. Over a sandbox's
    virtiofs mount flock holds inside one VM (2026-11-20) and does NOT reach the Mac: on
    2026-12-05 a guest took at once the flock the running Mac daemon held on daemon.lock. A mute
    from a sandbox is therefore not excluded from the bridge's compare-and-write; that needs one
    lock authority (the daemon applying a sandbox's mute), not built yet (docs/http-bridge.md).
    """
    with _voice_rlock:
        depth = getattr(_voice_depth, "n", 0)
        if depth:
            _voice_depth.n = depth + 1
            try:
                yield
            finally:
                _voice_depth.n -= 1
            return
        VOICE_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(VOICE_LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"{VOICE_LOCK_FILE} held for over {timeout_s:g}s") from None
                    time.sleep(0.01)  # sleep-ok: polling a lock another process holds
            _voice_depth.n = 1
            try:
                yield
            finally:
                _voice_depth.n = 0
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def voice_marks() -> list[list[object]]:
    """Every session's mute as written, sorted, the global mute and the default: what a mute anywhere changes.

    Part of the bridge's let_rev, so a page that read the list before any mute, of any room and
    by any writer, holds a revision that no longer matches. The global `muted` is the mute of
    every session with no flag of its own (roomvoice._muted), so it counts too (codex-tts, 12-05,
    after the installer's menu toggle let a stale list pass the compare).
    """
    raw = load_raw_config()
    marks: list[list[object]] = [
        ["*default", bool(raw.get("default_muted"))],
        ["*global", raw.get("muted") is True],
    ]
    try:
        files = sorted(TTS_SESSIONS_DIR.glob("*.json"))
    except OSError:
        files = []
    for sf in files:
        try:
            data = json.loads(sf.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and "muted" in data:
            marks.append([sf.stem, data.get("muted") is True])
    return marks


def set_session_muted(session_id: str, muted: bool, source: dict | None = None) -> None:
    """Mute or unmute one session; a mute keeps who set it and when (`muted_from`), an unmute drops it.

    2026-12-01: a bare `claude-tts mute` at 11:40Z kept a room silent until JMO asked at
    17:51Z, and nothing said who had muted it or when. source is state.pause_source()
    (the command, pid, the processes above it, host, session, time), written in the same file
    write as the flag so the two never disagree. A mute over a session already muted keeps the
    first writer, so "since" is when the session went silent; an unmute removes the record.
    """
    with voice_lock():
        atomic_write_json(session_file(session_id), apply_mute(session_read(session_id), muted, source))
    load_config(session_id)  # writes the card from the new state


def apply_mute(data: dict, muted: bool, source: dict | None = None) -> dict:
    """A session file's data with the mute set as set_session_muted sets it; data is changed and returned."""
    already = data.get("muted") is True and isinstance(data.get("muted_from"), dict)
    data["muted"] = muted
    if not muted:
        data.pop("muted_from", None)
    elif source and not already:
        data["muted_from"] = source
    return data


def session_del(session_id: str, key: str) -> None:
    """Delete a key from a session file. No-op if file/key missing."""
    sf = session_file(session_id)
    if not sf.exists():
        return
    data = session_read(session_id)
    if key in data:
        del data[key]
        atomic_write_json(sf, data)
        load_config(session_id)  # writes the card from the new state


# --- One Claude session's own name, over its room's ---

CLAUDE_SESSION_ID_RE = re.compile(r"[0-9A-Za-z-]{8,64}")
# A name file nobody has rewritten in this long belongs to a session long gone: each write
# prunes them, so the directory stays the size of the sessions named this month.
CLAUDE_NAME_KEEP_S = 30 * 86400


def claude_name_path(claude_session_id: str) -> Path | None:
    """The name file of one Claude session, or None for an id that is not one."""
    if not CLAUDE_SESSION_ID_RE.fullmatch(claude_session_id or ""):
        return None
    return CLAUDE_NAMES_DIR / f"{claude_session_id}.json"


def claude_session_own(claude_session_id: str) -> dict:
    """What one Claude session set for itself over its room: `name` and `muted`; {} for none."""
    path = claude_name_path(claude_session_id)
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def claude_session_name(claude_session_id: str) -> str:
    """The name this Claude session gave itself, or "" when it gave none."""
    return str(claude_session_own(claude_session_id).get("name") or "").strip()


def claude_session_muted(claude_session_id: str) -> bool:
    """True when this Claude session was muted on its own (`claude-tts mute --here`)."""
    return claude_session_own(claude_session_id).get("muted") is True


def set_claude_session_name(claude_session_id: str, name: str, now: float | None = None) -> Path:
    """Write (or with an empty name, remove) one Claude session's name; prunes stale files."""
    return set_claude_session_own(claude_session_id, "name", name, now)


def set_claude_session_own(claude_session_id: str, key: str, value: object, now: float | None = None) -> Path:
    """Set (a falsy value removes) one key of a Claude session's own file; prunes stale files.

    The file goes when nothing of the session's own is left in it, so a session that took
    back its name and its mute says and does what its room does.
    """
    path = claude_name_path(claude_session_id)
    if path is None:
        raise ValueError(f"not a Claude session id: {claude_session_id!r}")
    now = time.time() if now is None else now
    own = {k: v for k, v in claude_session_own(claude_session_id).items() if k in ("name", "muted")}
    if value:
        own[key] = value
    else:
        own.pop(key, None)
    if own:
        atomic_write_json(path, {**own, "claude_session_id": claude_session_id, "set_at": now})
    else:
        path.unlink(missing_ok=True)
    for old in CLAUDE_NAMES_DIR.glob("*.json") if CLAUDE_NAMES_DIR.is_dir() else ():
        try:
            if old != path and now - old.stat().st_mtime > CLAUDE_NAME_KEEP_S:
                old.unlink()
        except OSError:
            pass
    return path


# --- Voice card: what a session sounds like, resolved, for readers that must not shell out ---

VOICE_CARD_SCHEMA = 1


def voice_card_path(session_id: str) -> Path:
    """Return the path of a session's voice card in voice.d/."""
    return VOICE_CARDS_DIR / f"{session_id}.json"


def voice_card(cfg: TTSConfig) -> dict:
    """The card's fields from a resolved config. The contract is docs/voice-card.md: a field
    is added, never renamed or removed, without a bump of VOICE_CARD_SCHEMA."""
    if cfg.voice_kokoro or cfg.voice_kokoro_blend:
        backend, voice = "kokoro", cfg.voice_kokoro or cfg.voice_kokoro_blend
    elif cfg.voice_mlx:
        backend = "mlx"
        voice = f"{cfg.voice_mlx}:{cfg.speaker_mlx}" if cfg.speaker_mlx else cfg.voice_mlx
    elif cfg.voice_sherpa:
        backend = "sherpa"
        voice = f"{cfg.voice_sherpa}:{cfg.speaker_sherpa}" if cfg.speaker_sherpa >= 0 else cfg.voice_sherpa
    else:
        backend = "piper"
        voice = f"{cfg.voice}:{cfg.speaker_piper}" if cfg.speaker_piper >= 0 else cfg.voice
    return {
        "schema": VOICE_CARD_SCHEMA,
        "session": cfg.session_id,
        "name": cfg.name,
        "persona": cfg.active_persona,
        "placeholder": cfg.placeholder,
        "backend": backend,
        "voice": voice,
        "speed": cfg.speed,
        "muted": cfg.muted,
        "intermediate": cfg.intermediate,
        "mode": cfg.mode,
        "written_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "claude_tts": __version__,
    }


def write_voice_card(cfg: TTSConfig) -> None:
    """Write the session's card; never raises. A reader that finds no card shows nothing."""
    if not cfg.session_id:
        return
    try:
        atomic_write_json(voice_card_path(cfg.session_id), voice_card(cfg))
    except OSError:
        pass


def migrate_session(session_id: str) -> bool:
    """Migrate a single session from legacy config.json .sessions to sessions.d/.

    Returns True if migration happened, False if no legacy data or already migrated.
    """
    sf = session_file(session_id)
    if sf.exists():
        return False

    config = load_raw_config()
    sessions = config.get("sessions", {})
    legacy = sessions.get(session_id)
    if not legacy:
        return False

    TTS_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(sf, legacy)

    # Remove from config.json
    del sessions[session_id]
    if not sessions:
        config.pop("sessions", None)
    else:
        config["sessions"] = sessions
    save_raw_config(config)
    debug(f"Migrated session {session_id} from config.json to sessions.d/")
    return True


def maybe_cleanup() -> None:
    """Auto-cleanup stale session files. Throttled to once per hour.

    Logs removed sessions with full JSON for restoration.
    """
    marker = TTS_SESSIONS_DIR / ".last_cleanup"
    now = int(time.time())

    if marker.exists():
        try:
            last = int(marker.read_text().strip())
            if now - last < 3600:
                return
        except (ValueError, OSError):
            pass

    TTS_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(now))

    if not PROJECTS_DIR.is_dir():
        return

    for sf in TTS_SESSIONS_DIR.glob("*.json"):
        sid = sf.stem
        if not (PROJECTS_DIR / sid).is_dir():
            try:
                content = sf.read_text()
                debug(f"Auto-cleanup: removing {sid} | restore: echo '{content}' > {sf}")
                sf.unlink()
            except OSError as e:
                debug(f"Auto-cleanup failed for {sid}: {e}")


# --- Merged config loading ---


def load_config(session_id: str | None = None) -> TTSConfig:
    """Load fully merged TTS config for a session.

    Resolution chain:
        1. Session file (sessions.d/<id>.json)
        2. Global config (config.json) — persona values, project_personas, etc.
        3. Environment variable overrides
    """
    if session_id is None:
        session_id = get_session_id()
    assert isinstance(session_id, str)

    sid: str = session_id
    cfg = TTSConfig(session_id=sid)
    cfg.project_name = f"session-{sid[:8]}"

    # Step 1: Read session file (try migration first if needed)
    sf = session_file(sid)
    if not sf.exists():
        try:
            migrate_session(sid)
        except Exception:
            pass

    session_data = session_read(sid)
    cfg.raw_session = session_data
    cfg.name = str(session_data.get("name") or "").strip()

    # Step 2: Read global config
    config = load_raw_config()
    cfg.raw_config = config

    if not config:
        write_voice_card(cfg)
        return cfg

    cfg.mode = config.get("mode", "direct")
    cfg.default_muted = config.get("default_muted", False)
    cfg.global_muted = config.get("muted", False)

    # Determine effective persona: session > project > global
    session_persona = session_data.get("persona", "")
    if session_persona:
        cfg.active_persona = session_persona
    else:
        project_personas = config.get("project_personas", {})
        cfg.active_persona = project_personas.get(
            session_id,
            config.get("active_persona", "claude-prime"),
        )

    # Get persona settings
    personas = config.get("personas", {})
    persona = personas.get(cfg.active_persona, personas.get("claude-prime", {}))

    if persona:
        cfg.speed = float(persona.get("speed", 2.0))
        cfg.speed_method = persona.get("speed_method", "")
        cfg.voice = persona.get("voice", "en_US-hfc_male-medium")
        cfg.speaker_piper = int(persona.get("speaker_piper", -1))
        cfg.max_chars = int(persona.get("max_chars", 10000))
        cfg.voice_kokoro = persona.get("voice_kokoro", "")
        cfg.voice_kokoro_blend = persona.get("voice_kokoro_blend", "")
        cfg.voice_sherpa = persona.get("voice_sherpa", "")
        cfg.speaker_sherpa = int(persona.get("speaker_sherpa", -1))
        cfg.voice_mlx = persona.get("voice_mlx", "")
        cfg.speaker_mlx = persona.get("speaker_mlx", "")
        cfg.lang_mlx = persona.get("lang_mlx", "")
        cfg.pitch_filter = persona.get("pitch_filter", "")
        cfg.placeholder = persona.get("placeholder") is True

    # Step 3: Determine mute state
    # Priority: session-level > global mute > default_muted for new sessions
    session_muted = session_data.get("muted")
    if session_muted is not None:
        cfg.muted = bool(session_muted)
    elif cfg.global_muted:
        cfg.muted = True
    elif cfg.default_muted and not sf.exists():
        cfg.muted = True

    # Session overrides for speed and intermediate
    session_speed = session_data.get("speed")
    if session_speed is not None:
        cfg.speed = float(session_speed)

    session_intermediate = session_data.get("intermediate")
    if session_intermediate is not None:
        cfg.intermediate = bool(session_intermediate)

    # Environment variable overrides
    if env_speed := os.environ.get("CLAUDE_TTS_SPEED"):
        cfg.speed = float(env_speed)
    if env_method := os.environ.get("CLAUDE_TTS_SPEED_METHOD"):
        cfg.speed_method = env_method
    if env_voice := os.environ.get("CLAUDE_TTS_VOICE"):
        cfg.voice = env_voice
    if env_max := os.environ.get("CLAUDE_TTS_MAX_CHARS"):
        cfg.max_chars = int(env_max)

    write_voice_card(cfg)
    return cfg
