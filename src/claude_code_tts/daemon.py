"""TTS daemon — multi-session message bus for queue mode.

Monitors ~/.claude-tts/queue/ and plays TTS messages in order,
preventing overlap between multiple Claude sessions.

Absorbed from scripts/tts-daemon.py into the Python CLI.
"""

from __future__ import annotations

import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import wave
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from claude_code_tts import ledger as voice_ledger
from claude_code_tts import msgqueue, mutes, render, spoken, summonsound, volume
from claude_code_tts import state as daemon_state
from claude_code_tts.audio import _set_last_error as audio_set_last_error
from claude_code_tts.audio import (
    detect_player,
    player_command,
    reap_idle_workers,
    warm_mlx_workers,
    warm_sherpa_workers,
)
from claude_code_tts.audio import generate_speech as _generate_speech
from claude_code_tts.audio import last_engine as audio_last_engine
from claude_code_tts.audio import last_error as audio_last_error
from claude_code_tts.audio import last_fallback as audio_last_fallback
from claude_code_tts.bridge import (
    JOBS,
    Bridge,
    concat_wavs,
    estimated_marks,
    get_http_config,
    split_sentences,
    synthesize_with_marks,
    to_playback_ms,
)
from claude_code_tts.config import (
    DEFAULT_VOICE,
    TTS_CONFIG_DIR,
    VOICES_DIR,
    load_raw_config,
)
from claude_code_tts.filter import pronounce
from claude_code_tts.handy import AnalyzerThread, save_speech_wav
from claude_code_tts.level import normalize as normalize_level
from claude_code_tts.meeting import DEFAULT_IGNORE, MeetingWatch
from claude_code_tts.mic_watcher import MicWatcher
from claude_code_tts.msgqueue import NOW_LANE, PauseLedger, next_speakable, play_order, text_of
from claude_code_tts.outputdevice import OutputDeviceWatch
from claude_code_tts.reel import ReelWatch
from claude_code_tts.state import (
    UNSET,
    acquire_lock,
    clear_current_message,
    clear_heartbeat,
    clear_own_pid,
    clear_pid,
    describe_pause_source,
    ensure_pid_file,
    get_interrupted_message,
    heartbeat_age,
    held,
    hold,
    in_meeting,
    is_daemon_running,
    lets_through,
    may_play,
    pause_source,
    pid_alive,
    pid_is_daemon,
    read_output_device,
    read_playback_state,
    release_lock,
    set_meeting,
    set_paused,
    summon_allowed,
    take_respawn_marker,
    write_heartbeat,
    write_output_device,
    write_pid,
    write_playback_state,
    write_protocol_marker,
    write_release_marker,
    write_respawn_marker,
)
from claude_code_tts.tone import DEFAULT_TONE, ToneParams, classify_tone

# --- Daemon path constants (the state files live in state.py) ---

LOG_FILE = TTS_CONFIG_DIR / "daemon.log"
# Where the daemon keeps the WAVs it is about to play. One constant so a test can point it at
# its own directory: through 9.36.3 every path here said /tmp, and the startup sweep below
# deleted the WAVs of any other test run on the machine (the "flaky" sentence-stream test).
AUDIO_TMP_DIR = Path("/tmp")
# Rotate once to daemon.log.1 past this size; the daemon is meant to run for weeks.
LOG_MAX_BYTES = 5 * 1024 * 1024
# While audio plays: refresh the heartbeat this often, and say so in the log this often.
HEARTBEAT_INTERVAL_S = 1.0
PLAYING_LOG_INTERVAL_S = 30.0
# How often the loop looks for model workers idle past worker_idle_unload_s.
WORKER_REAP_EVERY_S = 30.0

# Default voice model
# (persona, voice) pairs already reported as missing, so the log says it once.
_missing_voice_warned: set[tuple[str, str]] = set()


def resolve_piper_voice(
    persona: str, persona_config: dict, *, other_engine: bool = False
) -> tuple[str, bool]:
    """Return the Piper voice to use for a persona and whether it is the default standing in.

    A missing voice is logged once per persona, not per message: a silent
    substitution sounds like the wrong voice with no trail to follow (found
    2026-09-21 when a new persona's model was on another machine). When a
    voice warned about earlier turns up installed, that is logged once too,
    so the log can say which voice is playing without anyone listening for
    it (asked by the house room, 2026-09-23). With other_engine the persona
    speaks through Kokoro or sherpa and its Piper voice is not checked.
    """
    voice_name = persona_config.get("voice", DEFAULT_VOICE)
    if other_engine:
        return voice_name, False
    key = (persona, voice_name)
    voice_path = VOICES_DIR / f"{voice_name}.onnx"
    if voice_path.exists():
        if key in _missing_voice_warned:
            _missing_voice_warned.discard(key)
            log(
                f"Voice {voice_name} for persona {persona} is installed now at {voice_path}; using it"
            )
        return voice_name, False
    if key not in _missing_voice_warned:
        _missing_voice_warned.add(key)
        log(
            f"Voice {voice_name} for persona {persona} is not installed at {voice_path}; "
            f"using {DEFAULT_VOICE}. Fetch it with: claude-tts-install --voice {voice_name}",
            "WARN",
        )
    return DEFAULT_VOICE, True


def describe_voice(
    persona: str,
    persona_config: dict,
    voice_kokoro: str = "",
    voice_kokoro_blend: str = "",
    voice_mlx: str = "",
    speaker_mlx: str = "",
) -> str:
    """One token naming the engine and voice a message will play with, for the log.

    `kokoro:<voice>`, `mlx:<model>[#voice]`, `sherpa:<model>[#speaker]`, or
    the Piper voice name, with ` (fallback)` when the default is standing in
    for a missing model.
    """
    if voice_mlx:
        # The message chose mlx for itself (engine "mlx"): its voice, not the persona's.
        return f"mlx:{voice_mlx}" + (f"#{speaker_mlx}" if speaker_mlx else "")
    blend = voice_kokoro_blend or persona_config.get("voice_kokoro_blend", "")
    kokoro = voice_kokoro or persona_config.get("voice_kokoro", "")
    if blend:
        return f"kokoro:{blend}"
    if kokoro:
        return f"kokoro:{kokoro}"
    mlx = persona_config.get("voice_mlx", "")
    if mlx:
        speaker_mlx = persona_config.get("speaker_mlx", "")
        return f"mlx:{mlx}" + (f"#{speaker_mlx}" if speaker_mlx else "")
    sherpa = persona_config.get("voice_sherpa", "")
    if sherpa:
        speaker = int(persona_config.get("speaker_sherpa", -1))
        return f"sherpa:{sherpa}" + (f"#{speaker}" if speaker >= 0 else "")
    voice, fell_back = resolve_piper_voice(persona, persona_config)
    if fell_back:
        return f"{voice} (fallback)"
    speaker = int(persona_config.get("speaker_piper", -1))
    return f"{voice}#{speaker}" if speaker >= 0 else voice


# Global state
_shutdown_requested = False
_daemon_mode = False

# The session whose message is playing or about to play; the hold is judged against it
# (state.may_play), so a room a person let through keeps speaking while the rest wait.
_SPEAKING: dict[str, Any] = {"session": "", "lane": "", "queued_at": None, "summon": False}

# Now blocks the bridge has queued ("asked") and how many of those the loop has seen settled
# ("settled"). While asked is ahead, whatever plays outside the now lane is cut off the way a
# pause cuts it, and the loop plays the now blocks before resuming it. The loop moves settled
# up to the count it read before a scan that found no now block it may play, so a click that
# lands during that scan keeps asked ahead: counters, not a flag, because the bridge thread
# and the loop thread both touch them with no lock.
_PREEMPT: dict[str, int] = {"asked": 0, "settled": 0}

# The TLDL reel's watch (reel.py), set by daemon_loop: the loop notes what a person's hold
# keeps and every outcome it writes; the watch's own thread makes the reel.
_REEL: ReelWatch | None = None


def request_preempt() -> None:
    """A now block is in the queue: cut off what plays, unless it is a now block itself."""
    _PREEMPT["asked"] += 1


def _preempt_pending() -> bool:
    return _PREEMPT["asked"] > _PREEMPT["settled"]


def _speaking(msg: dict) -> None:
    """Name the message playing or about to play; the hold and the preempt judge it."""
    _SPEAKING["session"] = str(msg.get("session_id", ""))
    _SPEAKING["lane"] = str(msg.get("lane") or "")
    _SPEAKING["queued_at"] = msg.get("timestamp")
    _SPEAKING["summon"] = bool(msg.get("summon"))


def apply_voice_ops() -> None:
    """Apply the mutes other machines queued (mutes.py); a failure is logged, never stops the loop."""
    try:
        mutes.apply_queued(log=log)
    except Exception as e:  # noqa: BLE001  a bad op file must not stop the voices
        log(f"Voice ops not applied this pass: {e}", "WARN")


def muted_at_play(msg: dict) -> bool:
    """Whether a reply's session is muted now, read from mutes.d at the moment it would play.

    The hook does not queue a muted session's reply, but a reply queued before a mute, or kept
    through a hold whose let-through list a stale write changed, reaches the player; the mute
    decides there too (codex-tts, 12-05). A person's click (the now lane) and anything with a
    source of its own (a summon, a bridge page) are the person's choice and are not a room's reply.
    The session's own flag, else the global mute; default_muted is how a new session starts, which
    the hook decided when it queued the reply.
    """
    if msg.get("type") == "control" or msg.get("source") or str(msg.get("lane") or "") == NOW_LANE:
        return False
    session = str(msg.get("session_id") or "")
    if not mutes.valid_session(session):
        return False
    try:
        return mutes.resolve(session, load_raw_config(), has_file=True)
    except Exception as e:  # noqa: BLE001  an unreadable store must not silence everyone
        log(f"Mute of {session} unread at play: {e}", "WARN")
        return False


def _may_play(state: dict, msg: dict) -> bool:
    return may_play(
        state,
        str(msg.get("session_id", "")),
        str(msg.get("lane") or ""),
        msg.get("timestamp"),
        summon=bool(msg.get("summon")),
    )


def _trimmed_while_held(state: dict, msg: dict) -> bool:
    """Whether a held message counts toward the hold's max_depth, the oldest of which are dropped.

    Never a room the person let through (a recording holds it too, it still plays after), a now
    block (a person's click), or the half-played message a hold put back: that one is the oldest
    in the queue and the one the person was hearing.
    """
    return not (
        _may_play(state, msg)
        or lets_through(str(msg.get("session_id", "")), state.get("let_through"))
        or str(msg.get("lane") or "") == NOW_LANE
        or msg.get("requeued")
    )


def held_now(state: dict | None = None) -> bool:
    """Whether the hold, or a now block waiting, stops what is playing or about to play."""
    s = read_playback_state() if state is None else state
    if _preempt_pending() and _SPEAKING["lane"] != NOW_LANE:
        return True
    return not may_play(
        s, _SPEAKING["session"], _SPEAKING["lane"], _SPEAKING["queued_at"], summon=bool(_SPEAKING["summon"])
    )


def take_stop_read(job_id: str | None, state: dict | None = None) -> bool:
    """Whether a stop_read in playback.json names this job; marks it cancelled and clears it.

    The pause hotkey writes it for a click playing through a hold (state.stop_read); from
    here on the read ends as a page's /stop ends it.
    """
    if not job_id:
        return False
    s = read_playback_state() if state is None else state
    if s.get("stop_read") != job_id:
        return False
    write_playback_state(stop_read=None)
    JOBS.update(job_id, state="cancelled")
    log(f"Stopped the read {job_id} that played through the hold; the hold stays")
    return True
# log() is called from the synth, bridge and mic-watcher threads too.
_log_lock = threading.Lock()


def clear_leftover_wavs() -> int:
    """Delete the WAVs a previous daemon left behind (killed mid-message or mid-prefetch)."""
    removed = 0
    for leftover in AUDIO_TMP_DIR.glob("tts_queue_*.wav"):
        leftover.unlink(missing_ok=True)
        removed += 1
    return removed


# --- Logging ---


def log(msg: str, level: str = "INFO") -> None:
    """Log a message to the daemon log file."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] [{level}] {msg}\n"

    if not _daemon_mode:
        print(line.strip())

    try:
        with _log_lock:
            try:
                if LOG_FILE.stat().st_size > LOG_MAX_BYTES:
                    LOG_FILE.replace(LOG_FILE.with_suffix(".log.1"))
            except OSError:
                pass
            with open(LOG_FILE, "a") as f:
                f.write(line)
    except Exception:
        pass


# An interrupted message in the state file older than this is history, not a resume.
RESUME_AFTER_RESTART_S = 300.0
# stop_daemon forces only after this long with the daemon idle (not speaking) and still alive.
STOP_IDLE_GRACE_S = 15.0


def kill_orphan_player(pid: int | None) -> bool:
    """Stop a player process a previous daemon left running; True if one was killed.

    2026-09-29: a daemon force-killed mid-message left its afplay alive, and
    the next daemon replayed the same message over it. Two voices at once.
    """
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    for _ in range(10):
        time.sleep(0.1)
        try:
            os.kill(pid, 0)
        except OSError:
            return True
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    return True


# --- WAV position helpers ---

# If less than this many seconds of audio remain, skip replay entirely
NEAR_END_THRESHOLD = 2.0

# A play killed sooner than this was never heard: a pause that landed between
# the last look and the player's first poll. It is not "near the end", however
# short the audio, so it replays instead of being dropped.
BARELY_STARTED_S = 0.1

# On resume, rewind this many REAL seconds (what you hear) from where
# we were interrupted. Converted to WAV-time using playback speed,
# so it feels like the same amount of re-listening regardless of speed.
# Default; "resume_rewind_seconds" in config.json overrides it.
REWIND_REAL_SECONDS = 3.0


def resume_rewind_seconds() -> float:
    """How many real seconds to rewind on resume: config.json or the default."""
    try:
        value = float(load_raw_config().get("resume_rewind_seconds", REWIND_REAL_SECONDS))
    except (TypeError, ValueError):
        return REWIND_REAL_SECONDS
    return max(0.0, value)


def get_wav_duration(wav_file: Path) -> float:
    """Get duration of a WAV file in seconds."""
    try:
        with wave.open(str(wav_file), "rb") as w:
            return w.getnframes() / w.getframerate()
    except Exception:
        return 0.0


def trim_wav(src: Path, dst: Path, start_seconds: float) -> bool:
    """Trim a WAV file, writing from start_seconds onward to dst.

    Returns True if the trimmed file has audio, False if nothing left.
    """
    try:
        with wave.open(str(src), "rb") as r:
            params = r.getparams()
            start_frame = int(start_seconds * params.framerate)
            if start_frame >= params.nframes:
                return False
            r.setpos(start_frame)
            remaining_frames = params.nframes - start_frame
            data = r.readframes(remaining_frames)

        with wave.open(str(dst), "wb") as w:
            w.setparams(params._replace(nframes=0))
            w.writeframes(data)
        return True
    except Exception as e:
        log(f"Failed to trim WAV: {e}", "ERROR")
        return False


def calculate_audio_position(elapsed_real: float, speed: float, speed_method: str) -> float:
    """Calculate how far into the original WAV we've played.

    With playback speed (afplay -r), real time and audio time differ:
    at 2x speed, 5 real seconds = 10 seconds of audio heard.
    With length_scale, speed is baked into the WAV, so real time = audio time.
    """
    if speed_method == "playback" and speed > 0:
        return elapsed_real * speed
    return elapsed_real


def rewind_amount(speed: float, speed_method: str) -> float:
    """Calculate WAV-time rewind amount for the current playback speed.

    We want REWIND_REAL_SECONDS of re-listening regardless of speed.
    At 2x playback, 3 real seconds = 6 WAV seconds to rewind.
    At 1x, it's just 3. At 0.5x, it's 1.5.
    With length_scale, speed is baked in, so real = WAV time.
    """
    real = resume_rewind_seconds()
    if speed_method == "playback" and speed > 0:
        return real * speed
    return real


# --- Persona/Config helpers ---

# A mic hold longer than this is a recording whose end the watcher never saw (Handy has
# paths that log no stop line, and there may be more). "mic_pause_max_s" in config.json
# overrides it; 0 disables the limit. A person's pause is never limited.
# 180 through 9.37.1 was too short: of 341 mic holds in the daemon log to 2026-09-30, seven
# ran past 180 s (longest 450 s), and on 09-30 alone three real dictations of 3 to 4 minutes
# were cut by the cap and a brother spoke over JMO each time. A stuck hold is visible (the
# "Still paused" line below, every minute) and the hotkey ends it; being talked over is not.
# 600 through 9.41.2 was still too short: every cap release in the log to 2026-10-02 (five)
# was a real dictation, the longest 14 min, and one of 10 min 20 s was cut 20 s early with
# the person still speaking. Since 9.41.3 the recording file Handy saves at the stop ends the
# hold too (MicWatcher polls Handy's recordings directory while a recording is open), so the
# cap is only for a recording that left neither a stop line nor a file, and 30 minutes is that
# last resort.
MIC_PAUSE_MAX_S = 1800.0

# While the queue is held, say so this often: who holds it, for how long, how much waits.
# A hold nobody can see is how 2026-09-30 14:54 to 16:58 went by with 60 messages waiting.
HOLD_NOTICE_EVERY_S = 60.0


def held_by(state: dict) -> str:
    """Who holds the queue, for the log: "meeting" over any pause, else paused_by ("user" when unset)."""
    if in_meeting(state):
        return "meeting" + (f" over a hold by {state.get('paused_by') or 'user'}" if state.get("paused") else "")
    return str(state.get("paused_by") or "user")


def pause_source_note(state: dict) -> str:
    """" (from claude-tts pause, pid 42 under bash, on mac, at 19:52:07Z)" for a person's pause that names its writer."""
    if state.get("paused_by") != "user":
        return ""
    words = describe_pause_source(state.get("paused_from"))
    return f" (from {words})" if words else " (from a writer that named nothing: an older claude-tts)"


def let_through_note(state: dict) -> str:
    """", letting X and Y through" for a hand hold with a list; " (recording)" while the mic adds to it."""
    if state.get("paused_by") != "user":
        return ""
    rooms = [str(r) for r in (state.get("let_through") or [])]
    note = f", letting {', '.join(rooms)} through" if rooms else ""
    if rooms and state.get("mic_held"):
        note += " (waiting on a recording)"
    return note


# What a message carries only while it is the one on deck; the queue file never has these.
_ON_DECK_ONLY = ("audio_position", "sentence_index", "audio_file", "played_s", "parts", "started_at", "preempted_at")


def requeue_interrupted(interrupted: dict) -> None:
    """Put a half-played message back in the queue under its own id and timestamp.

    Used when a person's hold lets another room through while this message, from a held
    room, was the one paused mid-play: the next pick would overwrite it as the message on
    deck and it would be lost. In the queue it keeps its place and replays whole on release.
    """
    fields = {k: v for k, v in interrupted.items() if k not in _ON_DECK_ONLY}
    msgqueue.write_message({**fields, "requeued": True})
    clear_current_message()
    log(f"Held room's interrupted message {fields.get('id', '?')} put back in the queue; it replays on release")


def hold_notices_due(held_s: float, every_s: float = HOLD_NOTICE_EVERY_S) -> int:
    """How many "still paused" lines a hold of held_s seconds should have produced so far."""
    if every_s <= 0 or held_s <= 0:
        return 0
    return int(held_s // every_s)


def recording_now(state: dict) -> bool:
    """Whether a recording holds the queue: a mic hold, or the mic under a person's hold."""
    return bool(state.get("paused")) and (state.get("paused_by") == "mic" or bool(state.get("mic_held")))


def mark_recording(recordings: PauseLedger, state: dict) -> None:
    """Mark recordings from state, a span opened at the recording's own start when state has it."""
    if not recording_now(state) or recordings.paused:
        recordings.mark(recording_now(state))
        return
    since = state.get("mic_held_since") if state.get("mic_held") else state.get("paused_since")
    try:
        start = min(float(since), time.time()) if since is not None else None
    except (TypeError, ValueError):
        start = None
    recordings.mark(True, now=start)


def mic_hold_expired(state: dict, held_s: float, max_s: float) -> bool:
    """True when a mic pause has outlived max_s and the loop should release it."""
    return bool(state.get("paused")) and state.get("paused_by") == "mic" and 0 < max_s < held_s


def hand_hold_recording_expired(state: dict, now: float, max_s: float) -> bool:
    """True when a recording under a person's hold has outlived max_s with no end seen.

    The person's pause is never limited; the recording flag on top of it is. Through 9.92.1 the
    cap read only a mic hold, so a recording under a hand hold that left neither a stop line nor
    a file held even the rooms let through until the person ended it in Handy (2026-11-22, 5 h 45 m).
    Clearing the flag keeps the hand hold and its let list as they were.
    """
    if not (state.get("paused") and state.get("paused_by") != "mic" and state.get("mic_held")):
        return False
    since = state.get("mic_held_since")
    if isinstance(since, bool) or not isinstance(since, (int, float)):
        return False
    return 0 < max_s < now - since



def get_queue_config() -> dict:
    """Get queue-specific config with defaults."""
    config = load_raw_config()
    defaults = {
        "max_depth": 20,
        "max_age_seconds": 300,
        "speaker_transition": "chime",
        "coalesce_rapid_ms": 500,
        "idle_poll_ms": 100,
        # A loaded model (sherpa, mlx) stays resident between messages and is
        # unloaded after this long unused; 0 keeps it for the daemon's life.
        "worker_idle_unload_s": 1800,
        # Synthesize the next message while the current one plays.
        "prefetch_next": True,
    }
    return {**defaults, **config.get("queue", {})}


def get_persona_config(persona_name: str) -> dict:
    """Get config for a specific persona."""
    config = load_raw_config()
    personas = config.get("personas", {})
    if persona_name in personas:
        return personas[persona_name]
    return {
        "voice": DEFAULT_VOICE,
        "speed": 2.0,
        "speed_method": "playback",
    }


# --- Audio (daemon-specific) ---


def normalize_target() -> float | None:
    """queue.normalize_dbfs: the speech level every WAV is brought to; None or false disables."""
    raw = load_raw_config().get("queue", {}).get("normalize_dbfs", DEFAULT_NORMALIZE_DBFS)
    if raw is None or raw is False:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def persona_gain_db(persona: str) -> float:
    """A persona's gain_db, added on top of the target for taste; 0 when unset."""
    try:
        return float(load_raw_config().get("personas", {}).get(persona, {}).get("gain_db", 0.0))
    except (TypeError, ValueError):
        return 0.0


def level_after_synthesis(output_file: Path, persona: str) -> None:
    """Even out loudness across engines: one line in the log per WAV, numbers first."""
    target = normalize_target()
    if target is None or not output_file.exists():
        return
    try:
        result = normalize_level(output_file, target, extra_db=persona_gain_db(persona))
    except Exception as e:  # a level problem must never cost the message
        log(f"Level [{persona}]: skipped ({e})", "WARN")
        return
    if result is None:
        return
    before, gain = result
    log(
        f"Level [{persona}]: speech {before.speech_dbfs:.1f} dBFS, peak {before.peak_dbfs:.1f}, "
        f"{before.seconds:.1f}s -> gain {gain:+.1f} dB (target {target:g})"
    )


FALLBACK_TELL_DEFAULT = "Spare voice standing in."


def fallback_tell_text() -> str:
    """The words the spare voice says before a reply its engine could not make; empty = none."""
    value = load_raw_config().get("fallback_tell", FALLBACK_TELL_DEFAULT)
    return str(value).strip() if value is not None else ""


def prepend_wav(head: Path, body: Path) -> bool:
    """Write head's audio in front of body's, in place; False (body untouched) on a mismatch."""
    try:
        with wave.open(str(head), "rb") as h, wave.open(str(body), "rb") as b:
            if (h.getnchannels(), h.getsampwidth(), h.getframerate()) != (
                b.getnchannels(),
                b.getsampwidth(),
                b.getframerate(),
            ):
                return False
            params = b.getparams()
            frames = h.readframes(h.getnframes()) + b.readframes(b.getnframes())
        tmp = body.with_name(body.name + ".tell")
        with wave.open(str(tmp), "wb") as w:
            w.setparams(params._replace(nframes=0))
            w.writeframes(frames)
        tmp.replace(body)
        return True
    except Exception as e:
        log(f"Fallback tell not joined: {e}", "ERROR")
        return False


def speak_fallback_tell(output_file: Path, persona: str) -> bool:
    """Put the tell in front of output_file, said by the Piper voice that just stood in.

    The tell goes straight to that Piper voice (audio.last_engine names it), never back
    through the engine that just failed: a second two-minute wait would be the wrong answer
    to the first. True when the WAV now starts with the tell.
    """
    tell = fallback_tell_text()
    engine = audio_last_engine()
    if not tell or not engine.startswith("piper:"):
        return False
    persona_config = get_persona_config(persona)
    tell_file = output_file.with_name(output_file.stem + "_tell.wav")
    try:
        made = _generate_speech(
            tell,
            voice_path=VOICES_DIR / f"{engine[len('piper:'):]}.onnx",
            speed=float(persona_config.get("speed", 2.0)),
            speed_method=str(persona_config.get("speed_method", "playback")),
            output_path=tell_file,
            pitch_filter=str(persona_config.get("pitch_filter", "")),
        )
        if made is None:
            log(f"Fallback tell not made: {audio_last_error()}", "WARN")
            return False
        return prepend_wav(tell_file, output_file)
    finally:
        tell_file.unlink(missing_ok=True)


def daemon_generate_speech(
    text: str,
    persona: str,
    output_file: Path,
    *args: Any,
    tell_on_fallback: bool = False,
    **kwargs: Any,
) -> bool:
    """Synthesize, then level: the one funnel every engine and every path goes through.

    A WAV from the Piper spare when the persona asked for another engine is one WARN line
    here, naming what spoke and why the asked engine did not: the "Speaking for" line names
    the plan, and until 9.49.3 nothing named the change (a reply in the wrong voice under GPU
    load, 2026-10-08). With tell_on_fallback the spare also says so before the words, so the
    listener knows the voice changed (JMO's choice of 2026-10-08, decision D48: a tell over a
    strict voice or a longer wait); message paths ask for it, announcements do not.
    """
    ok = _generate_speech_unleveled(text, persona, output_file, *args, **kwargs)
    if ok:
        fell_back = audio_last_fallback()
        if fell_back:
            told = tell_on_fallback and speak_fallback_tell(output_file, persona)
            log(
                f"Fallback voice for {persona}: spoke with {audio_last_engine()} because {fell_back}"
                f"{'; said so first' if told else ''} | {' '.join(text.split())[:50]}...",
                "WARN",
            )
        level_after_synthesis(output_file, persona)
    return ok


def _generate_speech_unleveled(
    text: str,
    persona: str,
    output_file: Path,
    voice_kokoro_override: str = "",
    voice_kokoro_blend_override: str = "",
    tone: ToneParams | None = None,
    voice_mlx_override: str = "",
    speaker_mlx_override: str = "",
    lang_mlx_override: str = "",
) -> bool:
    """Generate speech for daemon playback, resolving persona config.

    A non-empty voice_mlx_override means the message chose mlx for itself
    (`claude-tts speak --voice-mlx`): its model, voice and language play,
    and the persona's kokoro and sherpa voices stand aside for this call.

    If tone is provided, Piper's expressiveness parameters (noise_scale,
    noise_w_scale, sentence_silence) are set from the tone preset.

    Returns True on success.
    """
    import re

    # Clean punctuation clusters that make Piper produce noise artifacts.
    # Applied here so ALL text hitting Piper is safe, regardless of source.
    text = re.sub(r"([.!?])[)\]}>\"']+", r"\1", text)
    # The config's own words for names an engine says wrong; here so replies, speaker lines
    # and announcements all say them the same way.
    text = pronounce(text, load_raw_config().get("pronounce"))

    persona_config = get_persona_config(persona)

    kokoro_blend = voice_kokoro_blend_override or persona_config.get("voice_kokoro_blend", "")
    kokoro_voice = voice_kokoro_override or persona_config.get("voice_kokoro", "")
    speed = persona_config.get("speed", 2.0)
    speed_method = persona_config.get("speed_method", "playback")
    voice_sherpa = persona_config.get("voice_sherpa", "")
    speaker_sherpa = int(persona_config.get("speaker_sherpa", -1))
    voice_mlx = persona_config.get("voice_mlx", "")
    speaker_mlx = persona_config.get("speaker_mlx", "")
    lang_mlx = persona_config.get("lang_mlx", "")
    if voice_mlx_override:
        voice_mlx, speaker_mlx, lang_mlx = (
            voice_mlx_override,
            speaker_mlx_override,
            lang_mlx_override,
        )
        kokoro_voice = kokoro_blend = voice_sherpa = ""
    pitch_filter = persona_config.get("pitch_filter", "")
    voice_name, fell_back = resolve_piper_voice(
        persona, persona_config, other_engine=bool(voice_sherpa or voice_mlx or kokoro_voice)
    )
    # A speaker id belongs to the persona's own model; the default standing in has no such speaker.
    speaker_piper = int(persona_config.get("speaker_piper", -1))
    piper_speaker = speaker_piper if speaker_piper >= 0 and not fell_back else None
    voice_path = VOICES_DIR / f"{voice_name}.onnx"

    # Tone-aware generation parameters.
    # Only pass when tone is non-default — otherwise let Piper use its
    # own built-in defaults which are tuned per voice model.
    tone_kwargs: dict = {}
    if tone is not None and tone.name != "neutral":
        tone_kwargs["noise_scale"] = tone.noise_scale
        tone_kwargs["noise_w_scale"] = tone.noise_w_scale
        tone_kwargs["sentence_silence"] = tone.sentence_silence

    result = _generate_speech(
        text,
        voice_path=voice_path if voice_path.exists() else None,
        voice_kokoro=kokoro_voice,
        voice_kokoro_blend=kokoro_blend,
        voice_sherpa=voice_sherpa,
        speaker_sherpa=speaker_sherpa,
        voice_mlx=voice_mlx,
        speaker_mlx=speaker_mlx,
        lang_mlx=lang_mlx,
        speed=speed,
        speed_method=speed_method,
        speaker=piper_speaker,
        output_path=output_file,
        pitch_filter=pitch_filter,
        **tone_kwargs,
    )
    return result is not None


def synthesize_message(
    text: str,
    persona: str,
    audio_file: Path,
    *,
    want_marks: bool,
    speed: float,
    speed_method: str,
    voice_kokoro_override: str = "",
    voice_kokoro_blend_override: str = "",
    tone: ToneParams | None = None,
    voice_mlx_override: str = "",
    speaker_mlx_override: str = "",
    lang_mlx_override: str = "",
) -> tuple[bool, dict | None]:
    """Generate the WAV for one queue message, with timing marks if asked.

    Marks come from sentence-by-sentence synthesis (see bridge.py). If that
    fails for any sentence we fall back to one-piece synthesis and estimated
    marks, so a page asking for timing still gets audio and a best guess.
    """

    gen = sentence_generator(
        persona,
        voice_kokoro=voice_kokoro_override,
        voice_kokoro_blend=voice_kokoro_blend_override,
        tone=tone,
        voice_mlx=voice_mlx_override,
        speaker_mlx=speaker_mlx_override,
        lang_mlx=lang_mlx_override,
    )

    playback_speed = speed if speed_method == "playback" else 1.0
    started = time.monotonic()
    try:
        if want_marks:
            marks = synthesize_with_marks(text, gen, audio_file, playback_speed=playback_speed)
            if marks is not None:
                return True, marks
            log("Sentence-level synthesis failed, falling back to one piece", "WARN")
        if not gen(text, audio_file):
            return False, None
        if want_marks:
            return True, estimated_marks(
                text, get_wav_duration(audio_file), playback_speed=playback_speed
            )
        return True, None
    finally:
        log_synthesis_time(persona, audio_file, time.monotonic() - started)


def log_synthesis_time(persona: str, audio_file: Path, wall_s: float) -> None:
    """One line per synthesized message: speech made, time taken, the ratio.

    The worker has always known both numbers and the log kept neither, so "how fast is
    Kokoro under mlx on this Mac" had no answer on 2026-10-02 when the jmo room asked it
    to size pre-rendering. Nothing is logged for a failed synthesis (no file, or an empty one).
    """
    audio_s = get_wav_duration(audio_file) if audio_file.exists() else 0.0
    if audio_s <= 0:
        return
    rate = f"{audio_s / wall_s:.1f}x real time" if wall_s > 0 else "instant"
    log(f"Synthesized {audio_s:.1f}s of speech in {wall_s:.1f}s for {persona} ({rate})")


def daemon_play_audio(
    wav_file: Path, speed: float = 1.0, job_id: str | None = None
) -> tuple[bool, bool, float]:
    """Play a WAV file with pause-aware polling.

    Returns (success, was_killed, elapsed_seconds).
    was_killed=True means audio was interrupted by pause.
    elapsed_seconds is real wall-clock time the audio played.
    job_id names a bridge job; a /stop for its source cancels playback here,
    which returns (False, False, elapsed) with the job marked cancelled.
    """
    player = detect_player()
    if not player:
        log("No audio player available", "ERROR")
        return (False, False, 0.0)
    take_stop_read(job_id)
    if JOBS.state(job_id) == "cancelled":
        # A /stop landed between the caller's last look and here: start nothing.
        return (False, False, 0.0)
    if held_now():
        # So did a pause: report it as a kill at 0 s without making a sound.
        return (False, True, 0.0)

    try:
        cmd = player_command(player, wav_file, speed)

        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        write_playback_state(audio_pid=proc.pid)
        start_time = time.monotonic()
        log(f"Audio started (PID {proc.pid}), polling for pause...")

        # Heartbeat and the occasional log line are on the clock, not on a poll
        # count: a slow machine that takes 100 ms per poll must still refresh
        # the heartbeat every second or hooks will judge the daemon dead.
        last_heartbeat = start_time
        last_status_log = start_time
        while proc.poll() is None:
            state = read_playback_state()
            now = time.monotonic()
            if now - last_heartbeat >= HEARTBEAT_INTERVAL_S:
                write_heartbeat()
                last_heartbeat = now
            if now - last_status_log >= PLAYING_LOG_INTERVAL_S:
                log(
                    f"Still playing (PID {proc.pid}, {now - start_time:.0f}s, paused={state.get('paused')})"
                )
                last_status_log = now
            take_stop_read(job_id, state)
            if JOBS.cancelled(job_id):
                elapsed = time.monotonic() - start_time
                log(f"Audio cancelled by bridge (PID {proc.pid}) after {elapsed:.1f}s")
                try:
                    proc.terminate()
                    proc.wait(timeout=1)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                write_playback_state(audio_pid=None)
                JOBS.update(job_id, state="cancelled", position_ms=round(elapsed * 1000))
                return (False, False, elapsed)
            if held_now(state):
                elapsed = time.monotonic() - start_time
                log(f"Audio killed for pause (PID {proc.pid}) after {elapsed:.1f}s real time")
                try:
                    proc.terminate()
                    proc.wait(timeout=1)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                write_playback_state(audio_pid=None)
                return (False, True, elapsed)
            time.sleep(0.05)

        elapsed = time.monotonic() - start_time
        write_playback_state(audio_pid=None)
        return (proc.returncode == 0, False, elapsed)
    except Exception as e:
        log(f"Audio playback failed: {e}", "ERROR")
        write_playback_state(audio_pid=None)
        return (False, False, 0.0)


# --- Sentence streaming ---
#
# With speech_unit "sentence" a message is spoken one sentence at a time: the
# first sentence plays as soon as it is synthesized while the next ones are
# synthesized ahead in a thread. A pause lands on a sentence boundary and resume
# replays the cut sentence from its start, so no WAV is trimmed by the clock.


def speech_unit() -> str:
    """What the daemon synthesizes and plays as one piece: "message" or "sentence"."""
    unit = str(load_raw_config().get("speech_unit", "message")).strip().lower()
    return unit if unit in ("message", "sentence") else "message"


@dataclass
class StreamResult:
    """How a sentence stream ended.

    outcome is "done", "paused", "cancelled" or "failed". index is the sentence
    that was cut off (resume from it), or the one that failed to synthesize.
    parts are the sentence WAVs that exist; the caller keeps or deletes them.
    cut_played says the cut sentence had started playing (as opposed to a pause
    that landed while it was still being synthesized); remaining_s is then the
    WAV seconds left in it, for the near-end check. played_s is cumulative
    listening time across passes, seeded from played_before_s.
    """

    outcome: str
    index: int
    parts: list[Path] = field(default_factory=list)
    cut_played: bool = False
    remaining_s: float = 0.0
    played_s: float = 0.0


def sentence_generator(
    persona: str,
    *,
    voice_kokoro: str = "",
    voice_kokoro_blend: str = "",
    tone: ToneParams | None = None,
    voice_mlx: str = "",
    speaker_mlx: str = "",
    lang_mlx: str = "",
) -> Callable[[str, Path], bool]:
    """Bind a persona and voice overrides into the generate(sentence, path) call.

    One generator is one message. The first chunk the spare has to speak carries the tell;
    the chunks after it do not, so a stalled engine costs one tell per reply, not one per
    sentence.
    """
    told = False

    def gen(chunk: str, path: Path) -> bool:
        nonlocal told
        ok = daemon_generate_speech(
            chunk,
            persona,
            path,
            voice_kokoro_override=voice_kokoro,
            voice_kokoro_blend_override=voice_kokoro_blend,
            tone=tone,
            voice_mlx_override=voice_mlx,
            speaker_mlx_override=speaker_mlx,
            lang_mlx_override=lang_mlx,
            tell_on_fallback=not told,
        )
        if ok and audio_last_fallback():
            told = True
        return ok

    return gen


def play_sentences(
    sentences: list[str],
    audio_file: Path,
    generate: Callable[[str, Path], bool],
    *,
    speed: float = 1.0,
    speed_method: str = "playback",
    start_index: int = 0,
    job_id: str | None = None,
    lookahead: int = 2,
    played_before_s: float = 0.0,
) -> StreamResult:
    """Speak sentences[start_index:] in order, synthesizing ahead while one plays.

    generate(sentence, path) is the daemon's synthesis call. Parts are written
    next to audio_file as <stem>_<pass>_sN.wav, the pass token keeping a worker
    abandoned by an earlier pass from writing over this one. lookahead bounds how
    many sentences the synthesis thread may run ahead of playback. The stream
    stops at a sentence boundary on pause, bridge cancel or daemon shutdown.
    """
    n = len(sentences)
    if start_index >= n:
        return StreamResult("done", n, played_s=played_before_s)

    token = secrets.token_hex(3)
    part_paths = [audio_file.with_name(f"{audio_file.stem}_{token}_s{i}.wav") for i in range(n)]
    ready = [threading.Event() for _ in range(n)]
    ok = [False] * n
    stop = threading.Event()
    # The worker takes one slot per sentence it synthesizes; playback returns
    # one per sentence spoken, so synthesis never runs more than lookahead ahead.
    slots = threading.Semaphore(max(1, lookahead) + 1)

    def worker() -> None:
        for i in range(start_index, n):
            while not slots.acquire(timeout=0.2):
                if stop.is_set():
                    return
            if stop.is_set():
                return
            try:
                ok[i] = generate(sentences[i], part_paths[i]) and part_paths[i].exists()
            except Exception as e:  # a synthesis crash ends the stream, not the daemon
                log(f"Sentence {i} synthesis raised: {e}", "ERROR")
                ok[i] = False
            if stop.is_set():
                # The stream ended while this ran; nobody will play or delete it.
                part_paths[i].unlink(missing_ok=True)
                return
            ready[i].set()
            if not ok[i]:
                return

    t = threading.Thread(target=worker, name="tts-synth", daemon=True)
    t.start()
    play_speed = speed if speed_method == "playback" else 1.0
    parts: list[Path] = []
    played_s = played_before_s

    def cancelled(i: int) -> StreamResult:
        JOBS.update(job_id, state="cancelled", position_ms=round(played_s * 1000))
        return StreamResult("cancelled", i, parts, played_s=played_s)

    def held(i: int) -> StreamResult | None:
        """The stream's end if a stop, pause or shutdown is waiting, else None."""
        # A bridge /stop between plays marks the job cancelled without a cancel
        # request (there is no player to kill); JOBS.cancelled checks both.
        take_stop_read(job_id)
        if JOBS.cancelled(job_id):
            return cancelled(i)
        if held_now() or _shutdown_requested:
            return StreamResult("paused", i, parts, played_s=played_s)
        return None

    try:
        for i in range(start_index, n):
            while not ready[i].wait(timeout=0.2):
                if (end := held(i)) is not None:
                    return end
            # Also when the sentence was ready before the first look: a stop or
            # pause that landed while it synthesized must not wait for the poll.
            if (end := held(i)) is not None:
                return end
            if not ok[i]:
                return StreamResult("failed", i, parts, played_s=played_s)
            parts.append(part_paths[i])
            part_s = get_wav_duration(part_paths[i])
            if i == start_index:
                log(f"Sentence stream: first audio, sentence {i + 1}/{n}")
                if not JOBS.update_live(
                    job_id,
                    state="playing",
                    started_at=time.time(),
                    offset_ms=round(played_s * 1000),
                ):
                    parts.pop()  # never played
                    return cancelled(i)
            _, was_killed, elapsed = daemon_play_audio(part_paths[i], play_speed, job_id)
            slots.release()
            if JOBS.state(job_id) == "cancelled":
                return StreamResult("cancelled", i, parts, played_s=played_s)
            if was_killed:
                pos = calculate_audio_position(elapsed, speed, speed_method)
                played_s += elapsed
                return StreamResult(
                    "paused",
                    i,
                    parts,
                    cut_played=elapsed >= BARELY_STARTED_S,
                    remaining_s=max(0.0, part_s - pos),
                    played_s=played_s,
                )
            played_s += part_s / (play_speed if play_speed > 0 else 1.0)
        return StreamResult("done", n, parts, played_s=played_s)
    finally:
        stop.set()
        # Do not hold the daemon loop for a slow backend; an abandoned worker
        # deletes its own output (see worker) and the pass token keeps it apart.
        t.join(timeout=2.0)
        for path in part_paths:
            if path not in parts:
                path.unlink(missing_ok=True)


def stream_message(
    msg_info: dict,
    generate: Callable[[str, Path], bool],
    *,
    start_index: int = 0,
    msg_file: Path | None = None,
) -> None:
    """Speak one queue message sentence by sentence and settle its state.

    msg_info is the current_message record (text, session_id, speed, ...); on a
    pause it is written back with sentence_index and played_s so the next loop
    pass resumes from the cut sentence. msg_file, the queue entry, is removed
    once the message is settled, so a daemon that dies mid-stream and is not
    respawned quickly still finds it in the queue.
    """
    session_id = msg_info.get("session_id", "unknown")
    project = msg_info.get("project", "unknown")
    speed = float(msg_info.get("speed", 1.0))
    speed_method = msg_info.get("speed_method", "playback")
    job_id = msg_info.get("id") if msg_info.get("source") else None
    sentences = split_sentences(msg_info.get("text", ""))
    n = len(sentences)
    audio_file = AUDIO_TMP_DIR / f"tts_queue_{session_id}.wav"
    played_before = float(msg_info.get("played_s", 0.0))

    msg_info = dict(msg_info)
    msg_info["sentence_index"] = start_index
    # On deck before the job reads "synthesizing", as the whole-message path does: a hotkey
    # press that sees the job synthesizing must find the click it stops
    # (state.click_read_through_hold), not release every room. A /stop in between sees it
    # current with no player, clears it and marks it cancelled, and update_live refuses.
    write_playback_state(current_message=msg_info)
    if not JOBS.update_live(job_id, state="synthesizing", speed=speed):
        log(f"Cancelled by bridge before speaking: {project}")
        clear_current_message()
        if msg_file is not None:
            msg_file.unlink(missing_ok=True)
        return
    if start_index:
        log(f"Resuming at sentence {start_index + 1}/{n}: {sentences[start_index][:50]}...")

    result = play_sentences(
        sentences,
        audio_file,
        generate,
        speed=speed,
        speed_method=speed_method,
        start_index=start_index,
        job_id=job_id,
        played_before_s=played_before,
    )
    position_ms = round(result.played_s * 1000)

    def save_history() -> None:
        """Keep what this pass spoke in speech history as one WAV."""
        spoken = sentences[start_index : start_index + len(result.parts)]
        if result.parts and concat_wavs(result.parts, audio_file):
            save_speech_wav(
                audio_file,
                session_id=session_id,
                project=project,
                persona=msg_info.get("persona", ""),
                text=" ".join(spoken),
                speed=speed,
                tone=msg_info.get("tone", "neutral"),
                ledger_id=str(msg_info.get("id") or ""),
            )
            audio_file.unlink(missing_ok=True)

    try:
        if result.outcome == "paused":
            last = result.index == n - 1
            if last and result.cut_played and result.remaining_s <= NEAR_END_THRESHOLD:
                log(f"Interrupted near end ({result.remaining_s:.1f}s remaining), skipping replay")
                save_history()
                _outcome(msg_info, "played", played_s=round(result.played_s, 1), near_end=True)
                clear_current_message()
                JOBS.update(job_id, state="done", position_ms=position_ms)
                return
            msg_info["sentence_index"] = result.index
            msg_info["played_s"] = result.played_s
            write_playback_state(current_message=msg_info)
            JOBS.update(job_id, state="paused", position_ms=position_ms)
            why = "on unpause" if not _shutdown_requested else "after restart"
            log(
                f"Message interrupted at sentence {result.index + 1}/{n}, "
                f"will resume from its start {why}"
            )
            return
        if result.outcome == "cancelled":
            log(f"Cancelled by bridge: {project}")
            _outcome(msg_info, "cancelled", played_s=round(result.played_s, 1))
            clear_current_message()
            return
        if result.outcome == "failed":
            log(
                f"Failed to generate sentence {result.index + 1}/{n} for {project}: "
                f"{audio_last_error()}",
                "ERROR",
            )
            save_history()
            _outcome(msg_info, "failed", audio_last_error() or "synthesis failed", sentences=result.index, total=n)
            clear_current_message()
            if not result.parts and start_index == 0:
                JOBS.update(job_id, state="failed", error=audio_last_error())
            else:
                # Degradation over failure: what was spoken counts as the message.
                JOBS.update(job_id, state="done", position_ms=position_ms)
            return
        save_history()
        _outcome(msg_info, "played", played_s=round(result.played_s, 1))
        clear_current_message()
        JOBS.update(job_id, state="done", position_ms=position_ms, duration_ms=position_ms)
    finally:
        for part in result.parts:
            part.unlink(missing_ok=True)
        if msg_file is not None:
            msg_file.unlink(missing_ok=True)


def speaker_line(msg: dict) -> str:
    """The words a session says for itself when it takes the floor.

    The config's `speaker_lines` rules decide it, read at each change so an edit is heard at the
    next one (speakerline.py has the rule shape and the shipped "rooms" set). With no rule
    matching, "<name or project> says:", the line before 9.51.0.
    """
    from claude_code_tts.speakerline import speak_line

    return speak_line(msg, load_raw_config().get("speaker_lines")).line


def speaker_transition(
    transition: str,
    last_speaker: str,
    speaker_key: str,
    project: str,
    persona: str,
    speed: float,
    speed_method: str,
    who: str = "",
) -> None:
    """Mark a change of speaking session with a chime, a spoken name, or both.

    "chime" is the boop alone; "announce" the words (who, or "<project> says:" when the caller
    gave none) in the new speaker's own voice; "chime+announce" the boop and then the words
    (asked for 2026-10-08: "X of Y house in Z room" along with the boop; since
    9.54.0 the word comes first, "X of house Y in room Z"); "none" is silence.
    """
    if transition in ("chime", "chime+announce"):
        log(f"Speaker change: {last_speaker} -> {speaker_key}")
        play_chime()
    if transition in ("announce", "chime+announce"):
        words = who or f"{project} says:"
        log(f"Announcing speaker: {words}")
        announce_file = AUDIO_TMP_DIR / "tts_announce.wav"
        if daemon_generate_speech(words, persona, announce_file):
            if speed_method == "playback":
                daemon_play_audio(announce_file, speed)
            else:
                daemon_play_audio(announce_file)
            announce_file.unlink(missing_ok=True)
        time.sleep(0.3)


def play_chime() -> None:
    """Play a brief chime to indicate speaker change."""
    system_sounds = [
        "/System/Library/Sounds/Tink.aiff",
        "/System/Library/Sounds/Morse.aiff",
        "/System/Library/Sounds/Pop.aiff",
    ]
    for sound in system_sounds:
        if Path(sound).exists():
            player = detect_player()
            if player and player[0] == "afplay":
                try:
                    subprocess.run(
                        ["afplay", "-v", "0.3", sound],
                        check=True,
                        capture_output=True,
                    )
                    return
                except subprocess.CalledProcessError:
                    pass


def play_summon_sound(msg: dict, raw_config: dict, job_id: str | None) -> None:
    """Before a summon's words, its sound (summonsound.py): a soft chime or hum, or nothing.

    Called inside the summon's volume raise, so the sound is as loud as the words. It plays as the
    summon itself (held_now judges the summon), so a hold lets it through as it lets the words, and
    on the summon's job, so the pause hotkey during the sound stops the words too. Not replayed
    when a cut-off summon resumes: by then the person has heard it.
    """
    if not msg.get("summon"):
        return
    name, note = summonsound.choose(msg.get("summon_sound"), raw_config.get("summon_sound"))
    if note:
        log(f"Summon sound: {note}; playing {name}", "WARN")
    if name == "none":
        return
    path = AUDIO_TMP_DIR / f"tts_summon_{name}_{secrets.token_hex(4)}.wav"
    try:
        if not summonsound.write_wav(name, path):
            return
        log(f"Summon sound: {name}")
        daemon_play_audio(path, job_id=job_id)
    except OSError as e:
        log(f"Summon sound {name} not played: {e}", "WARN")
    finally:
        path.unlink(missing_ok=True)


def speak_announcement(text: str, persona: str = "claude-prime") -> None:
    """Speak a short announcement (daemon lifecycle messages); under a hold, log it instead.

    A hold means silence from every path, and a scheduled upgrade restarts the daemon at any
    hour, so "Voice daemon online" through the speakers at night is exactly what the hold was
    set to prevent. The hold itself is left as it is. A lifecycle line belongs to no room, so
    it keeps the global mute (`claude-tts mute --all`): a Mac muted that way stays silent when
    an upgrade restarts its daemon with no hold on.
    """
    if held(read_playback_state()):
        log(f"Held, so not spoken: {text}")
        return
    if mutes.all_state(load_raw_config())["muted"]:
        log(f"Muted (claude-tts mute --all), so not spoken: {text}")
        return
    audio_file = AUDIO_TMP_DIR / "tts_daemon_announce.wav"
    if daemon_generate_speech(text, persona, audio_file):
        persona_config = get_persona_config(persona)
        speed = persona_config.get("speed", 2.0)
        if persona_config.get("speed_method") == "playback":
            daemon_play_audio(audio_file, speed)
        else:
            daemon_play_audio(audio_file)
        audio_file.unlink(missing_ok=True)


# --- Control Messages ---


def _supervised() -> bool:
    """True when launchd or systemd started us and will restart us on exit 3.

    launchd sets XPC_SERVICE_NAME to the job label for agents it runs (a plain
    Terminal shell has it unset or "0"); systemd sets INVOCATION_ID.
    """
    xpc = os.environ.get("XPC_SERVICE_NAME", "")
    return (xpc not in ("", "0")) or bool(os.environ.get("INVOCATION_ID"))


def handle_control_message(msg: dict) -> None:
    """Handle a control message with pre_action, speech, and post_action."""
    pre_action = msg.get("pre_action")
    post_action = msg.get("post_action")
    text = text_of(msg)
    persona = msg.get("persona", "claude-prime")

    log(f"Control message: pre={pre_action}, post={post_action}, text={text[:50]!r}")

    if pre_action == "drain":
        log("Control: drain (no-op in serial mode)")

    if text.strip():
        speak_announcement(text, persona)

    if post_action == "restart":
        write_protocol_marker()
        msg_file = msg.get("_file")
        if msg_file:
            Path(msg_file).unlink(missing_ok=True)
        write_respawn_marker()
        clear_heartbeat()
        release_lock()
        if _supervised():
            log("Control: exiting for the service manager to restart us")
            sys.exit(3)
        # Nobody will respawn us, so become a fresh daemon in place. execv keeps the
        # PID (so the pid file stays right) and runs no atexit handlers. Found
        # 2026-09-22 when a control restart quietly killed a fork-started daemon.
        log("Control: no service manager, re-executing in place")
        os.execv(
            sys.executable,
            [sys.executable, "-m", "claude_code_tts.cli", "daemon", "foreground", "--lockpick"],
        )
    elif post_action == "reload_config":
        log("Control: reloading config")
    elif post_action == "stop":
        global _shutdown_requested
        _shutdown_requested = True
        log("Control: stop requested")


# --- Queue Management (the queue itself is msgqueue.py; these bind the daemon's log) ---


def write_control_message(
    text: str = "",
    pre_action: str | None = None,
    post_action: str | None = None,
) -> Path:
    """Write a control message to the queue directory."""
    return msgqueue.write_control_message(text, pre_action, post_action, log=log)


def get_queue_messages() -> list[dict]:
    """Get all messages in the queue, sorted by timestamp; a summon from a room not allowed is dropped."""
    return refuse_unallowed_summons(msgqueue.scan(log=log))


def refuse_unallowed_summons(msgs: list[dict]) -> list[dict]:
    """Drop each summon whose room config `summon_from` does not list, with its outcome; the rest.

    Here, where every pass reads the queue, so no path plays it and nothing raises the volume
    for it. The summoning command reads the outcome and exits 1 with the reason. Another room's
    words are not lost: they are in that room's voice ledger already.
    """
    if not any(m.get("summon") for m in msgs):
        return msgs
    summon_from = load_raw_config().get("summon_from")
    kept = []
    for m in msgs:
        if m.get("summon") and not summon_allowed(str(m.get("session_id", "")), summon_from):
            log(f"Summon {m.get('id', '?')} from {m.get('session_id', '?')} refused: summon_from does not list it")
            _dropped(m, "summon not allowed from this room")
            m["_file"].unlink(missing_ok=True)
            continue
        kept.append(m)
    return kept


def _cancel_removed_job(msg: dict) -> None:
    """Settle the job of a bridge message the queue dropped unplayed, as flush_source does.

    Without it the page polling GET /jobs/<id> reads "queued" forever, and evict_finished,
    which only evicts terminal states, never removes the job. A hook message has no
    source and its id is not a job, so it is left alone.
    """
    if msg.get("source"):
        JOBS.update(msg.get("id"), state="cancelled", position_ms=0)


def _outcome(msg: dict, outcome: str, reason: str = "", **extra: object) -> None:
    """One line in the daemon's voice ledger for how a hook's message ended.

    Bridge and control messages have jobs for this and are left alone. A summon has a job (so the
    pause hotkey can stop it) and a ledger row both: the room that summoned waits on that row
    to know whether it reached the person. A failed write is one WARN line; the queue goes on.
    """
    if msg.get("type") == "control" or (msg.get("source") and not msg.get("summon")):
        return
    session_id, msg_id = str(msg.get("session_id") or ""), msg.get("id")
    if not session_id or not msg_id:
        return
    if _REEL is not None:
        try:
            _REEL.note_outcome(msg, outcome, reason)
        except Exception as e:  # noqa: BLE001  the reel never costs the ledger its line
            log(f"TLDL reel could not note {msg_id} ({outcome}): {e}", "WARN")
    if not voice_ledger.record_outcome(session_id, str(msg_id), outcome, reason, extra=dict(extra)):
        log(f"Voice ledger write failed for {msg_id} ({outcome})", "WARN")


def _dropped(msg: dict, reason: str) -> None:
    """A message the queue removed unplayed: settle its job and write the outcome."""
    _cancel_removed_job(msg)
    _outcome(msg, "dropped", reason)


def cleanup_old_messages(
    max_age_seconds: int, ledger: PauseLedger | None = None, messages: list[dict] | None = None
) -> int:
    """Remove messages older than max_age, not counting paused time. Returns count removed."""
    return msgqueue.cleanup_old_messages(
        max_age_seconds, ledger, log=log, on_removed=lambda m: _dropped(m, "expired"), messages=messages
    )


def drop_superseded(
    messages: list[dict], supersedes: msgqueue.Supersedes, ledger: PauseLedger | None = None,
    recordings: PauseLedger | None = None,
) -> list[dict]:
    """messages without what a newer prompt in its session made stale, controls taken.

    The loop runs it first on its one scan of the pass, before ageing, trimming and the
    pick, so stale messages never cost another room a trim, and a supersede acts as soon as the
    loop sees it, not in its timestamp turn behind the messages it drops, and never reaches
    handle_control_message. supersedes remembers the cutoffs for a reply written late;
    recordings (see recording_now) spares a reply the person was speaking over.
    """
    kept = supersedes.apply(messages, log=log, ledger=ledger, recordings=recordings)
    kept_ids = {id(m) for m in kept}
    for m in messages:
        if id(m) not in kept_ids:
            _outcome(m, "dropped", "superseded")
    return kept


def drop_all_requested(messages: list[dict]) -> list[dict]:
    """`claude-tts kraken --drop` asked: drop what is queued, the half-played message too.

    Runs on the pass's one scan before the hold filter, so a held queue is dropped while it
    is still held and the release that follows finds nothing to replay. Each hook message
    gets a `dropped (kraken)` outcome; a bridge job is settled as cancelled.
    """
    if not any(msgqueue.is_drop_all(m) for m in messages):
        return messages
    # The interrupted message first: taking it rewrites playback.json, and the CLI releases
    # the hold (its own rewrite, from another process) the moment the control file is gone.
    # Done the other way round the daemon's write could land on top of the release and keep
    # the hold.
    interrupted = get_interrupted_message()
    dropped_ids: set[str] = set()

    def _drop(m: dict) -> None:
        dropped_ids.add(str(m.get("id") or ""))
        _dropped(m, "kraken")

    kept = msgqueue.apply_drop_all(messages, log=log, on_removed=_drop)
    preempted = read_playback_state().get("preempted_message")
    if preempted:
        # A message a now block cut off is half-played too: it would resume after the drop.
        write_playback_state(preempted_message=None)
        _dropped(preempted, "kraken")
        log(f"Drop-all: the message from {preempted.get('project', 'unknown')} a now block cut off is dropped too")
    if interrupted:
        if str(interrupted.get("id") or "") in dropped_ids:
            log("Drop-all: the interrupted message was also queued; one outcome written")
        else:
            _dropped(interrupted, "kraken")
            log(f"Drop-all: the interrupted message from {interrupted.get('project', 'unknown')} is dropped too")
    return kept


def enforce_max_depth(
    max_depth: int, ledger: PauseLedger | None = None, messages: list[dict] | None = None
) -> int:
    """Remove oldest messages if queue exceeds max depth; held and control messages are exempt."""
    return msgqueue.enforce_max_depth(
        max_depth, ledger, log=log, on_removed=lambda m: _dropped(m, "depth"), messages=messages
    )


DEFAULT_NORMALIZE_DBFS = -16.0




def register_queued_bridge_jobs() -> int:
    """Put every queued bridge message back in the job registry after a restart.

    The registry lives in memory and the queue on disk, so a graceful restart
    keeps the blocks a page queued but forgot their ids: every poll answered
    404 while the blocks still played. Recreating the entries as "queued" from
    the files lets GET /jobs?source= and /jobs/<id> find them again. Returns the
    count.
    """
    count = 0
    for msg in get_queue_messages():
        if msg.get("source") and msg.get("id") and JOBS.get(str(msg["id"])) is None:
            JOBS.create(
                str(msg["id"]),
                source=msg["source"],
                project=msg.get("project", msg["source"]),
                persona=msg.get("persona", ""),
                lane=msg.get("lane", ""),
            )
            count += 1
    return count


# --- Main Daemon Loop ---


@dataclass
class PreparedMessage:
    """One queue message with every field the loop needs, resolved once.

    Built by prepare_message() for the message about to be spoken and for
    the one after it (see Prefetch), so both are spoken with the same rules.
    """

    msg: dict
    msg_file: Path
    session_id: str
    project: str
    text: str
    persona: str
    persona_config: dict
    job_id: str | None
    want_marks: bool
    tone: ToneParams
    speed: float
    speed_method: str
    effective_speed: float
    effective_speed_method: str
    voice_kokoro: str
    voice_kokoro_blend: str
    voice_mlx: str
    speaker_mlx: str
    lang_mlx: str
    voice_label: str
    speaker_key: str
    audio_file: Path
    current_msg_info: dict


def prepare_message(msg: dict, raw_config: dict) -> PreparedMessage:
    """Resolve a queue message against its persona and the daemon config."""
    session_id = msg.get("session_id", "unknown")
    project = msg.get("project", "unknown")
    text = text_of(msg)
    persona = msg.get("persona", "claude-prime")
    # Bridge messages carry a source; their id is a job the page polls.
    job_id = msg.get("id") if msg.get("source") else None
    want_marks = bool(msg.get("want_marks"))

    # Classify content tone for expressive speech.
    # Tone modulation is opt-in via config until parameter ranges
    # are validated with each voice model. noise_scale/noise_w_scale
    # values that work for one model can produce static on another.
    tone_enabled = raw_config.get("tone_modulation", False)
    tone = classify_tone(text) if tone_enabled else DEFAULT_TONE
    if tone_enabled and tone.name != "neutral":
        log(f"Tone: {tone.name} (noise={tone.noise_scale}, silence={tone.sentence_silence})")

    persona_config = get_persona_config(persona)
    speed = msg.get("speed", persona_config.get("speed", 2.0))
    speed_method = msg.get("speed_method", persona_config.get("speed_method", "playback"))
    voice_kokoro = msg.get("voice_kokoro", "")
    voice_kokoro_blend = msg.get("voice_kokoro_blend", "")
    # Hook messages carry the persona's mlx fields too, and the persona
    # is the authority for those; only a message that chose mlx for
    # itself ("engine": "mlx", from `speak --voice-mlx`) overrides.
    voice_mlx = msg.get("voice_mlx", "") if msg.get("engine") == "mlx" else ""
    speaker_mlx = msg.get("speaker_mlx", "") if voice_mlx else ""
    lang_mlx = msg.get("lang_mlx", "") if voice_mlx else ""
    voice_label = describe_voice(
        persona, persona_config, voice_kokoro, voice_kokoro_blend, voice_mlx, speaker_mlx
    )

    # Sherpa applies speed during synthesis: don't also apply at playback.
    sherpa_plays = bool(persona_config.get("voice_sherpa")) and not (
        voice_kokoro
        or voice_kokoro_blend
        or voice_mlx
        or persona_config.get("voice_kokoro")
        or persona_config.get("voice_kokoro_blend")
        or persona_config.get("voice_mlx")
    )
    effective_speed_method = "length_scale" if sherpa_plays else speed_method
    effective_speed = speed * tone.speed_factor

    # One WAV per message, named by the message: the next message is
    # synthesized while this one plays, and two in a row from one session
    # must not share a file.
    tag = "".join(ch for ch in str(msg.get("id") or "") if ch.isalnum())[:12] or secrets.token_hex(
        4
    )
    audio_file = AUDIO_TMP_DIR / f"tts_queue_{session_id}_{tag}.wav"

    current_msg_info = {
        "session_id": session_id,
        "project": project,
        "name": str(msg.get("name") or ""),
        "text": text,
        "persona": persona,
        "speed": effective_speed,
        "speed_method": effective_speed_method,
        "voice_kokoro": voice_kokoro,
        "voice_kokoro_blend": voice_kokoro_blend,
        "voice_mlx": voice_mlx,
        "speaker_mlx": speaker_mlx,
        "lang_mlx": lang_mlx,
        "pitch_filter": msg.get("pitch_filter", ""),
    }
    if msg.get("lane"):
        # A cut-off now block resumes as one, and a cut-off room is not taken for a now block;
        # the queue time is what a hold is judged against (state.may_play).
        current_msg_info["lane"] = str(msg["lane"])
        current_msg_info["timestamp"] = msg.get("timestamp")
    if job_id:
        current_msg_info["id"] = job_id
        current_msg_info["source"] = msg.get("source")
        current_msg_info["want_marks"] = want_marks
    elif msg.get("id"):
        # A hook message keeps its id on deck, so a resume after a cut writes its outcome in
        # the voice ledger under it; with no source it is no bridge job (2026-11-20: a reply
        # cut by a recording and resumed left no row).
        current_msg_info["id"] = str(msg["id"])
    if msg.get("summon"):
        # A cut-off summon resumes as one: through the hold, never through a call, as loud.
        current_msg_info["summon"] = True
        if msg.get("volume") is not None:
            current_msg_info["volume"] = msg["volume"]

    return PreparedMessage(
        msg=msg,
        msg_file=msg["_file"],
        session_id=session_id,
        project=project,
        text=text,
        persona=persona,
        persona_config=persona_config,
        job_id=job_id,
        want_marks=want_marks,
        tone=tone,
        speed=speed,
        speed_method=speed_method,
        effective_speed=effective_speed,
        effective_speed_method=effective_speed_method,
        voice_kokoro=voice_kokoro,
        voice_kokoro_blend=voice_kokoro_blend,
        voice_mlx=voice_mlx,
        speaker_mlx=speaker_mlx,
        lang_mlx=lang_mlx,
        voice_label=voice_label,
        # The name is part of who speaks: two sessions of one room with names of their own
        # (`claude-tts name --here`) are two speakers, and the floor changes between them.
        speaker_key=f"{session_id}:{project}" + (f":{msg['name']}" if msg.get("name") else ""),
        audio_file=audio_file,
        current_msg_info=current_msg_info,
    )


def synthesize_prepared(p: PreparedMessage) -> tuple[bool, dict | None]:
    """The one-piece synthesis of a prepared message into its audio_file."""
    return synthesize_message(
        p.text,
        p.persona,
        p.audio_file,
        want_marks=p.want_marks,
        speed=p.effective_speed,
        speed_method=p.effective_speed_method,
        voice_kokoro_override=p.voice_kokoro,
        voice_kokoro_blend_override=p.voice_kokoro_blend,
        tone=p.tone,
        voice_mlx_override=p.voice_mlx,
        speaker_mlx_override=p.speaker_mlx,
        lang_mlx_override=p.lang_mlx,
    )


class Prefetch:
    """Synthesizes the next queue message while the current one plays.

    One slot. start() runs synthesize_prepared in a thread; take(msg_file)
    waits for it and hands the result back when it is for that very file,
    otherwise discards it (the message was flushed, trimmed or expired
    meanwhile) and deletes its WAV. wait() is for anything about to
    synthesize on the loop's thread: the model workers serialise callers and
    a caller kept waiting falls through to Piper, so the loop never
    synthesizes while a prefetch is in flight.
    """

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._prepared: PreparedMessage | None = None
        self._result: tuple[bool, dict | None] = (False, None)

    @property
    def pending(self) -> Path | None:
        return self._prepared.msg_file if self._prepared is not None else None

    def start(self, prepared: PreparedMessage) -> None:
        self.discard()
        if not prepared.msg_file.exists():
            return  # flushed between the queue read and now
        # Compare-and-set: a /stop that cancelled the job meanwhile must win.
        if prepared.job_id and not JOBS.advance(prepared.job_id, when="queued", to="synthesizing"):
            return
        self._prepared = prepared
        self._result = (False, None)

        def run() -> None:
            try:
                self._result = synthesize_prepared(prepared)
            except Exception as e:  # noqa: BLE001  a prefetch must never take the loop down
                log(f"Prefetch of the next message ({prepared.project}) failed: {e}", "WARN")
                audio_set_last_error(f"prefetch failed: {e}")
                self._result = (False, None)

        self._thread = threading.Thread(target=run, name="tts-prefetch", daemon=True)
        self._thread.start()

    def wait(self) -> None:
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    def discard(self) -> None:
        """Forget the slot: wait for its synthesis, delete its WAV, put a live job back to queued."""
        self.wait()
        prepared, self._prepared = self._prepared, None
        if prepared is None:
            return
        prepared.audio_file.unlink(missing_ok=True)
        if prepared.job_id:
            if prepared.msg_file.exists():
                JOBS.advance(
                    prepared.job_id, when="synthesizing", to="queued"
                )  # it will be picked later
            else:
                JOBS.advance(prepared.job_id, when="synthesizing", to="cancelled")

    def discard_if_gone(self) -> None:
        """Drop a prefetch whose queue file no longer exists (flushed, trimmed, expired).

        take() would discard it too, but only when another message is picked;
        with an empty queue the WAV would otherwise sit until one arrives.
        """
        if self._prepared is not None and not self._prepared.msg_file.exists():
            self.discard()

    def take(self, msg_file: Path) -> tuple[PreparedMessage, bool, dict | None] | None:
        """The prefetched synthesis of msg_file, or None; anything else is discarded."""
        self.wait()
        if self._prepared is None:
            return None
        if self._prepared.msg_file != msg_file:
            self.discard()
            return None
        prepared, result = self._prepared, self._result
        self._prepared = None
        return prepared, result[0], result[1]


def message_claim_key(msg: dict) -> tuple[str, str]:
    """The spoken-store key of a queue message and how to name it in a log line.

    The message's own id: a replay or a bridge double carries the same id, while two
    different messages saying "Done." in one project do not. A message without an id (no
    writer since the v:1 format leaves one out) falls back to its project and normalized
    text, and the name says so.
    """
    mid = msg.get("id")
    if isinstance(mid, str) and mid:
        return spoken.digest("queue-id", mid), f"message {mid}"
    project = str(msg.get("project", "unknown"))
    return (
        spoken.digest("project-text", project, spoken.normalize(text_of(msg))),
        "message without an id (keyed by project and text)",
    )


def claim_message(msg: dict) -> spoken.Claim | None:
    """Claim a dequeued message in the daemon's spoken store; None for a duplicate, logged.

    Claimed at dequeue, so a message flushed, aged out or trimmed before its turn never
    claims, and the replay of a paused message (which comes back through playback state, not
    the queue) never meets its own claim. The drop is silent; `daemon stats` counts it.
    """
    project = str(msg.get("project", "unknown"))
    key, what = message_claim_key(msg)
    claim = spoken.claim(daemon_state.SPOKEN_DIR, key, spoken.DAEMON_MIN_TTL_S)
    if claim is None:
        log(f"Duplicate dropped: {project}, {what}, already spoken")
    elif not claim.stored and spoken.first_unusable_notice(daemon_state.SPOKEN_DIR):
        log(f"Spoken store unusable at {daemon_state.SPOKEN_DIR}; doubles are not dropped until it is fixed")
    return claim


RENDER_CHUNK_CHARS = 400  # one loop pass synthesizes at most this much of a render


def render_chunks(text: str, limit: int = RENDER_CHUNK_CHARS) -> list[str]:
    """The text in sentences, any sentence over limit cut at word boundaries; none empty, none over limit.

    A single word longer than limit is cut at limit itself (codex-tts, 12-05, on 9.99.1:
    "z" * 10000 came back as one 10,000-character chunk, one synthesis holding the loop).
    """
    chunks: list[str] = []
    for sentence in split_sentences(text):
        piece = ""
        for word in sentence.split():
            while len(word) > limit:
                if piece:
                    chunks.append(piece)
                    piece = ""
                chunks.append(word[:limit])
                word = word[limit:]
            if not word:
                continue
            if piece and len(piece) + 1 + len(word) > limit:
                chunks.append(piece)
                piece = word
            else:
                piece = f"{piece} {word}" if piece else word
        if piece:
            chunks.append(piece)
    return chunks


class RenderWork:
    """One render job (render.py), made one chunk per daemon loop pass; never played.

    codex-tts, 12-05, on 9.99.0: a 1 MB file synthesized in one call held the loop for minutes,
    and nothing played or was served meanwhile. Each step() synthesizes one chunk (a sentence,
    or RENDER_CHUNK_CHARS of one), so between two chunks the loop plays a message, reads the
    hold, beats its heartbeat. Synthesized as the play path would speak it (prepare_message:
    persona, voice, tone, pronounce), with no speaker line and no sound. A job older than
    render_keep_hours is dropped: its caller gave up long ago and its clip would be pruned at once.
    The job file goes whatever the outcome, so a job that fails is not retried forever; a daemon
    stopped mid-render leaves the file, and the next start makes the clip from the beginning.
    Its parts are tts_queue_* WAVs, which the startup sweep removes.
    """

    def __init__(self, path: Path, raw_config: dict) -> None:
        self.path = path
        self.raw_config = raw_config
        self.word = ""  # the outcome once finished
        self.parts: list[Path] = []
        self.index = 0
        self.chunks: list[str] = []
        self.p: PreparedMessage | None = None
        self.gen: Callable[[str, Path], bool] | None = None
        job = render.read_job(path)
        if job is None:
            log(f"Render job {path.name} is unreadable; removed", "WARN")
            path.unlink(missing_ok=True)
            self.word = "dropped"
            return
        self.job = job
        self.session_id, self.render_id = job["session_id"], job["id"]
        self.ledger_id = str(job.get("ledger_id") or "")
        self.keep_hours, self.max_mb = render.limits(load_raw_config())
        queued_at = job.get("timestamp")
        if isinstance(queued_at, (int, float)) and time.time() - queued_at > self.keep_hours * 3600:
            log(f"Render {self.render_id} for {self.session_id} queued "
                f"{(time.time() - queued_at) / 3600:.1f} h ago; dropped")
            self._outcome("dropped", "stale")
            return
        self.chunks = render_chunks(job["text"])
        if not self.chunks:
            self._outcome("dropped", "empty")
            return
        p = prepare_message({**job, "_file": path}, raw_config)
        self.p = p
        self.gen = sentence_generator(
            p.persona, voice_kokoro=p.voice_kokoro, voice_kokoro_blend=p.voice_kokoro_blend, tone=p.tone,
            voice_mlx=p.voice_mlx, speaker_mlx=p.speaker_mlx, lang_mlx=p.lang_mlx,
        )
        log(f"Rendering {self.render_id} for {p.project} [{p.persona}, {p.voice_label}] in "
            f"{len(self.chunks)} chunk(s): {p.text[:50]}...")

    @property
    def done(self) -> bool:
        return bool(self.word)

    def _outcome(self, word: str, reason: str = "", **extra: object) -> str:
        if self.ledger_id and not voice_ledger.record_outcome(
            self.session_id, self.ledger_id, word, reason, extra={"render_id": self.render_id, **extra}
        ):
            log(f"Voice ledger write failed for render {self.render_id} ({word})", "WARN")
        self.path.unlink(missing_ok=True)
        self.cleanup()
        self.word = word
        return word

    def cleanup(self) -> None:
        for part in self.parts:
            part.unlink(missing_ok=True)
        self.parts = []
        if self.p is not None:
            self.p.audio_file.unlink(missing_ok=True)

    def fail(self, why: str) -> str:
        log(f"Render {self.render_id} failed: {why}", "ERROR")
        return self._outcome("failed", why)

    def step(self) -> bool:
        """Synthesize the next chunk, or finish the clip after the last; True once it is done."""
        if self.done:
            return True
        assert self.p is not None and self.gen is not None
        if not self.path.exists():
            # Taken away under it (a person cleared the job directory): nothing to make or answer.
            log(f"Render {self.render_id}: its job file is gone; stopped")
            self.cleanup()
            self.word = "dropped"
            return True
        if self.index < len(self.chunks):
            part = self.p.audio_file.with_name(f"{self.p.audio_file.stem}_r{self.index}.wav")
            self.parts.append(part)
            if not (self.gen(self.chunks[self.index], part) and part.exists()):
                self.fail(audio_last_error() or "synthesis failed")
                return True
            self.index += 1
            return False
        self.finish()
        return True

    def finish(self) -> str:
        p = self.p
        assert p is not None
        if not concat_wavs(self.parts, p.audio_file):
            return self.fail("the chunks did not join into one WAV")
        clip = render.convert(p.audio_file, render.room_dir(self.session_id) / self.render_id)
        if clip is None:
            return self.fail("could not write the clip")
        duration = get_wav_duration(p.audio_file)
        return _render_card_and_outcome(
            p, clip, duration, self.session_id, self.render_id, self.ledger_id, self.keep_hours, self.max_mb,
            self._outcome,
        )


def _render_raised(path: Path, e: Exception) -> None:
    """A render job that raised: logged, its outcome failed, the job removed, never retried each pass."""
    log(f"Render job {path.name} raised: {e}; removed", "ERROR")
    raised = render.read_job(path) or {}
    if raised.get("ledger_id"):
        voice_ledger.record_outcome(
            raised["session_id"], str(raised["ledger_id"]), "failed", f"raised: {e}",
            extra={"render_id": raised["id"]},
        )
    path.unlink(missing_ok=True)


def render_job(path: Path, raw_config: dict) -> str:
    """One render job made in one go, step by step; the outcome word. The loop uses RenderWork."""
    work = RenderWork(path, raw_config)
    while not work.step():
        pass
    return work.word


def _render_card_and_outcome(
    p: PreparedMessage, clip: Path, duration: float, session_id: str, render_id: str, ledger_id: str,
    keep_hours: float, max_mb: float, outcome: Callable[..., str],
) -> str:
    playback_rate = p.effective_speed if p.effective_speed_method == "playback" else 1.0
    card = {
        "id": render_id,
        "ledger_id": ledger_id,
        "session_id": session_id,
        "project": p.project,
        "persona": p.persona,
        "voice": p.voice_label,
        "text": p.text,
        "file": clip.name,
        "format": "aac" if clip.suffix == ".m4a" else "wav",
        "bytes": clip.stat().st_size,
        "duration_s": round(duration, 2),
        "playback_rate": round(playback_rate, 3),
        "created_at": time.time(),
    }
    try:
        render.write_card(clip, card)
    except OSError as e:
        log(f"Render {render_id}: card not written ({e}); the clip stands", "WARN")
    pruned = render.prune(keep_hours, max_mb, keep=clip)
    if pruned.aged or pruned.over_cap:
        log(
            f"Render prune: {pruned.aged} clip(s) over {keep_hours:g} h, {pruned.over_cap} over the "
            f"{max_mb:g} MB cap, {pruned.bytes_freed / 1e6:.1f} MB freed"
        )
    log(f"Rendered {render_id}: {clip} ({clip.stat().st_size / 1e3:.0f} kB, {duration:.1f}s at rate 1, "
        f"play at {playback_rate:g})")
    return outcome(render.OUTCOME_RENDERED, path=str(clip), duration_s=card["duration_s"], playback_rate=card["playback_rate"])


def _bridge_room_voice(room: str, on: bool | None) -> dict | None:
    """The bridge's /voice: the room's one switch (roomvoice.py), read (on None) or set.

    daemon_up True: the bridge answers from inside the daemon, so its heartbeat is beside the point.
    """
    from claude_code_tts import roomvoice

    if on is None:
        return roomvoice.room_voice(room, daemon_up=True)
    source = daemon_state.pause_source("bridge POST /voice", process=False)
    return roomvoice.set_room_voice(room, on, daemon_up=True, source=source)


def daemon_loop(lockpick: bool = False) -> None:
    """Main daemon processing loop."""
    global _shutdown_requested

    if not acquire_lock(lockpick=lockpick, log=log):
        log("Another daemon is already running. Exiting.", "ERROR")
        print("Another daemon is already running. Use --lockpick to force takeover.")
        sys.exit(1)

    _shutdown_by_signal = False
    clear_leftover_wavs()
    volume.restore_left_over(log)  # a daemon that died mid-summon must not leave the Mac loud

    def handle_shutdown(signum: int, _frame: object) -> None:
        global _shutdown_requested
        nonlocal _shutdown_by_signal
        _shutdown_requested = True
        _shutdown_by_signal = True
        log(f"Shutdown requested (signal {signum}), finishing current work...")

    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    log("Daemon starting...")
    write_pid()
    msgqueue.ensure_dir()
    # This machine is where mutes run in-process; mutes queued while no daemon ran (a sandbox's)
    # are applied now, before the bridge, the announcement or any reply can play (mutes.py).
    try:
        mutes.write_host_file()
    except OSError as e:
        log(f"Could not write {mutes.HOST_FILE}: {e}; every mute is queued for this daemon", "WARN")
    apply_voice_ops()

    config = get_queue_config()
    poll_interval = config["idle_poll_ms"] / 1000.0
    last_speaker: str | None = None

    log(
        f"Queue config: max_depth={config['max_depth']}, "
        f"max_age={config['max_age_seconds']}s, "
        f"transition={config['speaker_transition']}"
    )

    write_protocol_marker()
    write_release_marker()

    # Loopback HTTP bridge for browser pages (off unless http.enabled in config).
    bridge: Bridge | None = None
    http_config = get_http_config()
    if http_config.get("enabled"):
        bridge = Bridge(
            log_fn=log,
            read_playback_state=read_playback_state,
            clear_current_message=clear_current_message,
            set_paused=lambda paused: set_paused(paused, source=pause_source("bridge POST /pause", process=False)),
            mic_hold_max_s=lambda: float(load_raw_config().get("mic_pause_max_s", MIC_PAUSE_MAX_S)),
            set_let_through=lambda rooms: hold(rooms, pause_source("bridge POST /pause let", process=False)),
            read_output_device=read_output_device,
            preempt=request_preempt,
            room_voice=_bridge_room_voice,
        )
        if not bridge.start(http_config):
            bridge = None
    else:
        log("HTTP bridge disabled (claude-tts bridge enable to turn it on)")

    # --- Detect restart type ---
    # Respawn marker with recent timestamp = controlled restart (upgrade/config).
    # Missing or old marker = cold start (reboot, crash, manual start).
    is_respawn = take_respawn_marker()

    # --- Clear stale state from previous daemon run ---
    # audio_pid and mic-pause are always stale (process is dead, mic isn't
    # recording across restarts). current_message is only preserved on
    # controlled respawn — on cold start it's from a previous session.
    startup_state = read_playback_state()
    reregistered = register_queued_bridge_jobs()
    if reregistered:
        log(f"Re-registered {reregistered} queued bridge job(s) left by the previous daemon")
    stale_fields: list[str] = []
    if startup_state.get("audio_pid") is not None:
        if kill_orphan_player(startup_state.get("audio_pid")):
            log(
                f"Killed the previous daemon's player (PID {startup_state['audio_pid']}) still speaking"
            )
        stale_fields.append("audio_pid")
    # A mic hold the previous daemon left is live if it is younger than the cap:
    # an upgrade restart lands mid-dictation (2026-10-01, 139 s into a 147 s one;
    # the old rule called every mic pause stale and the new daemon spoke over JMO).
    # Handy's stop line, which the watcher tails for, releases it; the cap is the
    # bound if that line never comes.
    raw_config = load_raw_config()
    mic_pause_max_s = float(raw_config.get("mic_pause_max_s", MIC_PAUSE_MAX_S))
    mic_hold_kept = False
    hold_since = 0.0
    if startup_state.get("paused") and startup_state.get("paused_by") == "mic":
        try:
            # paused_since survives later writes; updated_at moves on each of them.
            hold_since = float(startup_state.get("paused_since") or startup_state.get("updated_at") or 0)
            hold_age = time.time() - hold_since
        except (TypeError, ValueError):
            hold_age = float("inf")
        if 0 <= hold_age <= mic_pause_max_s and raw_config.get("mic_aware_pause", False):
            # Only the watcher can end it (Handy's stop line); without the watcher it
            # would stand to the cap for nothing.
            mic_hold_kept = True
            log(f"Keeping the previous daemon's mic hold from {hold_age:.0f}s ago until Handy logs the stop")
        else:
            stale_fields.append("mic-pause")
    # Shutdown lets a message finish (graceful above all: never lose the place,
    # never two voices), so a current_message left behind is either a sentence
    # stream stopped at a boundary (sentence_index), a pause (audio_position),
    # or a crash. The first two resume if recent. One with neither never
    # started to play; its queue file is still there and will speak it, so
    # keeping it would speak it twice.
    interrupted_recently = (
        isinstance(startup_state.get("current_message"), dict)
        and (
            startup_state["current_message"].get("audio_position") is not None
            or startup_state["current_message"].get("sentence_index") is not None
        )
        and time.time() - float(startup_state.get("updated_at") or 0) <= RESUME_AFTER_RESTART_S
    )
    if (
        startup_state.get("current_message") is not None
        and not is_respawn
        and not interrupted_recently
    ):
        stale_fields.append("current_message")
    elif interrupted_recently and not is_respawn:
        log("Resuming the message the previous daemon stopped in")
    # A message a now block cut off resumes on the same terms: only when it was cut recently.
    preempted = startup_state.get("preempted_message")
    if isinstance(preempted, dict) and not is_respawn:
        try:
            cut_at = float(preempted.get("preempted_at") or 0)
        except (TypeError, ValueError):
            cut_at = 0.0
        if time.time() - cut_at > RESUME_AFTER_RESTART_S:
            stale_fields.append("preempted_message")
    if startup_state.get("stop_read"):
        # A stop for a read the previous daemon played; no job here carries that id. When it
        # names the message on deck, the person asked for that read to end: it does not resume.
        stale_fields.append("stop_read")
        on_deck = startup_state.get("current_message")
        if isinstance(on_deck, dict) and on_deck.get("id") == startup_state["stop_read"]:
            if "current_message" not in stale_fields:
                stale_fields.append("current_message")
    if stale_fields:
        write_playback_state(
            audio_pid=None,
            current_message=None if "current_message" in stale_fields else UNSET,
            preempted_message=None if "preempted_message" in stale_fields else UNSET,
            stop_read=None if "stop_read" in stale_fields else UNSET,
            paused=False if "mic-pause" in stale_fields else None,
            paused_by=None if "mic-pause" in stale_fields else UNSET,
        )
        log(f"Cleared stale state from previous run: {', '.join(stale_fields)}")

    write_heartbeat(force=True)

    # A recording flag over a hand hold is the previous daemon's; its watcher is gone and
    # this one's start sets the flag again if Handy is still recording.
    if startup_state.get("mic_held"):
        write_playback_state(mic_held=False)
        log("Cleared the previous daemon's recording flag over the hand hold; the watcher sets it again if needed")

    # Start mic-aware pause watcher BEFORE the startup announcement.
    # If Handy is actively recording, the watcher will pause us before
    # we start talking over the user.
    mic_watcher: MicWatcher | None = None
    if raw_config.get("mic_aware_pause", False):
        resume_delay = raw_config.get("mic_resume_delay_ms", 800)
        mic_watcher = MicWatcher(
            log_fn=log,
            read_playback_state=read_playback_state,
            write_playback_state=write_playback_state,
            resume_delay_ms=resume_delay,
            stale_start_s=mic_pause_max_s,
        )
        if not mic_watcher.start(carried_recording=mic_hold_kept):
            log("Mic watcher failed to start (Handy log not found)", "WARN")
            mic_watcher = None
            if mic_hold_kept:
                mic_hold_kept = False
                set_paused(False)
                log("Released the previous daemon's mic hold: no watcher to end it")
    else:
        log("Mic-aware pause disabled (set mic_aware_pause: true in config.json to enable)")

    # Which device the Mac plays through, for a reader that cannot hear it (output-device.json,
    # `claude-tts status` Output line, GET /pause). macOS only; elsewhere nothing starts.
    output_watch: OutputDeviceWatch | None = OutputDeviceWatch(log_fn=log, write_state=write_output_device)
    if output_watch is not None and not output_watch.start():
        output_watch = None
        write_output_device(None)  # a file an earlier daemon left on another machine says nothing here

    # The meeting hold (meeting.py): while a call app has the microphone, no voice plays. macOS
    # only, and off until a real call has been measured (`claude-tts meeting --seconds N` prints
    # what the probe sees); "meeting_hold": true in config.json turns it on. The default lives
    # here, not in DEFAULT_CONFIG, so turning it on later reaches every install. A hold the
    # previous daemon left stands until this watch sees the microphone free.
    carried_meeting = read_playback_state().get("meeting")
    carried_apps = carried_meeting.get("apps") if isinstance(carried_meeting, dict) else None
    meeting_watch: MeetingWatch | None = None
    if raw_config.get("meeting_hold", False):
        meeting_watch = MeetingWatch(
            log_fn=log,
            write_meeting=set_meeting,
            ignore=lambda: [str(a) for a in load_raw_config().get("meeting_ignore", list(DEFAULT_IGNORE))],
            release_after_s=float(raw_config.get("meeting_release_after_s", 10.0)),
            carried=[str(a) for a in carried_apps] if isinstance(carried_apps, list) else None,
        )
        if not meeting_watch.start():
            meeting_watch = None
    else:
        log("Meeting hold off (set meeting_hold: true in config.json to hold every voice during a call)")
    if meeting_watch is None and carried_apps:
        set_meeting(None)
        log("Released the previous daemon's meeting hold: no meeting watch here to end it")

    # The TLDL reel (D269): what a person's hold keeps, as a minute of highlights.
    global _REEL
    reel_watch = ReelWatch(
        log_fn=log,
        read_state=read_playback_state,
        may_play=lambda s, session: may_play(s, session),
        load_config=load_raw_config,
        enqueue=msgqueue.write_message,
        queued=get_queue_messages,
    )
    _REEL = reel_watch
    reel_watch.start()

    # Start Handy voice analyzer if recordings directory exists
    handy_analyzer: AnalyzerThread | None = None
    if raw_config.get("handy_analyzer", True):
        handy_analyzer = AnalyzerThread(log_fn=log)
        if not handy_analyzer.start():
            handy_analyzer = None
    else:
        log("Handy analyzer disabled (set handy_analyzer: true in config.json to enable)")

    if is_respawn:
        log("Quick respawn detected, skipping startup announcement")
    else:
        speak_announcement("Voice daemon online. Ready when you are.")
        log("Startup announcement complete")

    # Pre-warm sherpa workers after startup announcement so the first real
    # speech request isn't blocked on model load. Runs synchronously here;
    # the daemon is idle at this point so blocking is fine.
    personas = raw_config.get("personas", {})
    if any(p.get("voice_sherpa") for p in personas.values()):
        log("Pre-warming sherpa worker(s)...")
        warm_sherpa_workers(personas)
        log("Sherpa worker(s) ready")
    if any(p.get("voice_mlx") for p in personas.values()):
        # A model load takes seconds from the cache and minutes on a first
        # download; playback must not wait for it, so warm in the background.
        def _warm_mlx() -> None:
            ready = warm_mlx_workers(personas)
            log(f"mlx worker(s) ready: {', '.join(ready) if ready else 'none (see debug.log)'}")

        threading.Thread(target=_warm_mlx, name="mlx-warm", daemon=True).start()

    ledger = PauseLedger()
    if mic_hold_kept and not read_playback_state().get("paused"):
        mic_hold_kept = False  # the watcher found Handy's stop in the log and released it
    if startup_state.get("paused") and (startup_state.get("paused_by") != "mic" or mic_hold_kept):
        # A restart while paused (an upgrade mid-meeting, or mid-dictation) keeps
        # the hold from the moment of the pause, which is the last write to the
        # state file; for a mic hold that also starts the cap's clock there.
        try:
            ledger.mark(True, now=hold_since or float(startup_state.get("paused_since") or startup_state.get("updated_at") or time.time()))
        except (TypeError, ValueError):
            ledger.mark(True)
        log("Started paused; holding the queue since the pause")
    last_reap = time.monotonic()
    hold_notices = 0  # "Still paused" lines logged for the current hold
    last_source: object = startup_state.get("paused_from")  # the writer the log last named
    prefetch = Prefetch()
    supersedes = msgqueue.Supersedes(keep_s=float(config["max_age_seconds"]))
    # Only the spans a recording held the queue: a reply that waited through one is not stale
    # against the prompt that recording made. Forgotten on restart, as the ledger is.
    recordings = PauseLedger()
    # The claim of the message this pass dequeued, until it has played (or is held for a
    # replay). The catch-all below gives it back: an exception between the claim and the
    # player would otherwise leave the file to meet its own claim on the next pass and be
    # dropped as a duplicate of itself, played zero times.
    unplayed_claim: spoken.Claim | None = None
    # A render in progress, made one chunk per pass (RenderWork); while it runs an idle pass
    # does not sleep, so the clip is not slowed by the poll interval.
    render_work: RenderWork | None = None

    def idle(seconds: float) -> None:
        if render_work is None:
            time.sleep(seconds)

    while not _shutdown_requested:
        unplayed_claim = None
        try:
            if write_heartbeat() and ensure_pid_file():
                log("daemon.pid was missing (a status check elsewhere removed it); written again", "WARN")
            apply_voice_ops()  # before this pass reads the queue, so no reply plays past a mute
            if time.monotonic() - last_reap >= WORKER_REAP_EVERY_S:
                last_reap = time.monotonic()
                msgqueue.sweep_orphan_temps(log)
                idle_s = float(config.get("worker_idle_unload_s", 1800))
                for name in reap_idle_workers(idle_s):
                    log(
                        f"Unloaded {name} worker: unused for {idle_s / 60:.0f} min; it reloads on the next message"
                    )
            # A render makes no sound, so no hold, pause, call or mute waits for it. One chunk
            # per pass, on this thread, after any prefetch (one caller per worker); the rest of
            # the pass goes on as if there were none, so playback and the hold keep their pace.
            if render_work is None:
                jobs = render.pending_jobs()
                if jobs:
                    try:
                        render_work = RenderWork(jobs[0], raw_config)
                    except Exception as e:  # noqa: BLE001  one bad job is removed, never retried each pass
                        _render_raised(jobs[0], e)
                    if render_work is not None and render_work.done:
                        render_work = None
            if render_work is not None:
                work = render_work
                prefetch.wait()
                try:
                    if work.step():
                        render_work = None
                except Exception as e:  # noqa: BLE001
                    work.cleanup()
                    _render_raised(work.path, e)
                    render_work = None
            state = read_playback_state()
            preempt_seen = _PREEMPT["asked"]
            was_paused = ledger.paused
            ledger.mark(held(state))
            mark_recording(recordings, state)
            letting_through = False
            if held(state):
                # Paused holds the queue: nothing expires. A person's hold may let named rooms
                # through (JMO 2026-10-02); their messages are the only ones picked, everyone
                # else's wait where they are, the newest max_depth of them: a four-hour focus
                # held 731 on 2026-10-19, and a count that only grows says nothing.
                source = state.get("paused_from")
                if not was_paused:
                    hold_notices = 0
                    log(f"Paused by {held_by(state)}; holding the queue{let_through_note(state)}{pause_source_note(state)}")
                elif isinstance(source, dict) and source != last_source:
                    # A person's pause written over a hold already on (a hold over a mic pause,
                    # a second `hold --let`): the first line named another writer, or none.
                    log(f"Paused by {held_by(state)} again{let_through_note(state)}{pause_source_note(state)}")
                last_source = source
                due = hold_notices_due(ledger.open_for(), HOLD_NOTICE_EVERY_S)
                if due > hold_notices:
                    hold_notices = due
                    log(
                        f"Still paused by {held_by(state)} for "
                        f"{ledger.open_for():.0f}s, {len(get_queue_messages())} message(s) waiting"
                        f"{let_through_note(state)}"
                    )
                if mic_hold_expired(state, ledger.open_for(), mic_pause_max_s):
                    log(
                        f"Mic hold of {ledger.open_for():.0f}s passed mic_pause_max_s={mic_pause_max_s:.0f}"
                        " with no end of recording seen; resuming",
                        "WARN",
                    )
                    set_paused(False)
                    continue
                now = time.time()
                if hand_hold_recording_expired(state, now, mic_pause_max_s):
                    log(
                        f"Recording under the hand hold open {now - float(state['mic_held_since']):.0f}s passed "
                        f"mic_pause_max_s={mic_pause_max_s:.0f} with no end of recording seen; the rooms let "
                        "through may speak again, the hand hold stays",
                        "WARN",
                    )
                    write_playback_state(mic_held=False)
                    continue
                # Supersedes act on the whole held queue: a new prompt in a held room makes its
                # older replies as stale as in any other, and its control would otherwise wait,
                # counted as waiting, until the release (36 of 56 on 2026-10-20).
                scanned = drop_superseded(drop_all_requested(get_queue_messages()), supersedes, ledger, recordings)
                allowed = [m for m in scanned if _may_play(state, m)]
                if _REEL is not None:
                    try:
                        _REEL.note_held(state, [m for m in scanned if not _may_play(state, m)])
                    except Exception as e:  # noqa: BLE001  the reel never stops the trim below
                        log(f"TLDL reel could not note the held queue: {e}", "WARN")
                enforce_max_depth(config["max_depth"], None, [m for m in scanned if _trimmed_while_held(state, m)])
                # A message cut off on deck that the hold lets play (a click a recording paused,
                # a room let through) resumes with nothing queued; else it waits for a release.
                on_deck_msg = state.get("current_message")
                on_deck_may = isinstance(on_deck_msg, dict) and _may_play(state, on_deck_msg)
                if not allowed and not on_deck_may:
                    idle(poll_interval)
                    continue
                letting_through = True
                queued = allowed
            else:
                if was_paused:
                    log(f"Resumed with {len(get_queue_messages())} message(s) waiting")
                # One scan per pass, in this order: supersedes (the controls on it and the
                # remembered cutoffs), then ageing, then trimming, then the pick. Stale
                # messages go first, so an overflow trims a stale reply, not another
                # room's older one.
                queued = drop_superseded(drop_all_requested(get_queue_messages()), supersedes, ledger, recordings)
                cleanup_old_messages(config["max_age_seconds"], ledger, queued)
                enforce_max_depth(config["max_depth"], ledger, queued)
            JOBS.evict_finished()

            # A now block plays first. What it cut off waits in preempted_message, out of
            # current_message (which the now block takes), and resumes when no now block it
            # may play is left. The preempt is settled by a scan that found no now block.
            now_waiting = any(str(m.get("lane") or "") == NOW_LANE for m in queued)
            if _preempt_pending() and not now_waiting:
                _PREEMPT["settled"] = max(_PREEMPT["settled"], preempt_seen)

            # Check for interrupted message to replay first
            on_deck = read_playback_state()
            interrupted = on_deck.get("current_message")
            if interrupted and now_waiting and str(interrupted.get("lane") or "") != NOW_LANE:
                if on_deck.get("preempted_message"):
                    requeue_interrupted(interrupted)  # cut twice before it resumed: replays whole
                else:
                    # One write moves it, so a crash leaves it in one place or the other.
                    write_playback_state(current_message=None, preempted_message={**interrupted, "preempted_at": time.time()})
                    log(f"Cut off {interrupted.get('project', 'unknown')} for a now block; it resumes after")
                interrupted = None
            elif interrupted:
                write_playback_state(current_message=None)  # taken, as get_interrupted_message takes it
            elif not interrupted and not now_waiting:
                interrupted = read_playback_state().get("preempted_message") or None
                if interrupted:
                    write_playback_state(preempted_message=None)
                    log(f"Resuming {interrupted.get('project', 'unknown')}, cut off by a now block")
            if interrupted and letting_through and not _may_play(state, interrupted):
                # A held room's half-played message goes back to the queue, in its place, so a
                # room let through can speak now; it replays from its start on release.
                if queued:
                    requeue_interrupted(interrupted)
                interrupted = None
            if interrupted and muted_at_play(interrupted):
                # Muted since it was cut off: the rest of it is not spoken either (mutes.py).
                log(f"Muted, so not resumed: {interrupted.get('session_id')} ({interrupted.get('id')})")
                _outcome(interrupted, "dropped", "muted")
                interrupted = None
            if interrupted:
                prefetch.wait()  # never synthesize on this thread while a prefetch runs
                session_id = interrupted.get("session_id", "unknown")
                _speaking(interrupted)
                persona = interrupted.get("persona", "claude-prime")
                persona_config = get_persona_config(persona)
                i_speed = interrupted.get("speed", persona_config.get("speed", 2.0))
                i_speed_method = interrupted.get(
                    "speed_method", persona_config.get("speed_method", "playback")
                )
                i_voice_kokoro = interrupted.get("voice_kokoro", "")
                i_voice_blend = interrupted.get("voice_kokoro_blend", "")
                i_voice_mlx = interrupted.get("voice_mlx", "")
                i_speaker_mlx = interrupted.get("speaker_mlx", "")
                i_lang_mlx = interrupted.get("lang_mlx", "")
                prev_audio_pos = interrupted.get("audio_position", 0.0)
                i_job_id = interrupted.get("id") if interrupted.get("source") else None

                if "sentence_index" in interrupted:
                    i_tone = (
                        classify_tone(interrupted.get("text", ""))
                        if raw_config.get("tone_modulation", False)
                        else DEFAULT_TONE
                    )

                    with volume.raised(interrupted.get("volume"), log):
                        stream_message(
                            interrupted,
                            sentence_generator(
                                persona,
                                voice_kokoro=i_voice_kokoro,
                                voice_kokoro_blend=i_voice_blend,
                                tone=i_tone,
                                voice_mlx=i_voice_mlx,
                                speaker_mlx=i_speaker_mlx,
                                lang_mlx=i_lang_mlx,
                            ),
                            start_index=int(interrupted.get("sentence_index", 0)),
                        )
                    continue

                # Regenerate the full WAV, sentence by sentence if the page
                # wants marks, so its offsets line up with the first pass.
                audio_file = AUDIO_TMP_DIR / f"tts_queue_{session_id}.wav"
                i_ok, _ = synthesize_message(
                    interrupted.get("text", ""),
                    persona,
                    audio_file,
                    want_marks=bool(interrupted.get("want_marks")),
                    speed=i_speed,
                    speed_method=i_speed_method,
                    voice_kokoro_override=i_voice_kokoro,
                    voice_kokoro_blend_override=i_voice_blend,
                    voice_mlx_override=i_voice_mlx,
                    speaker_mlx_override=i_speaker_mlx,
                    lang_mlx_override=i_lang_mlx,
                )
                if i_ok:
                    wav_duration = get_wav_duration(audio_file)
                    remaining = wav_duration - prev_audio_pos

                    # Near the end? Skip replay entirely (ghost interruption)
                    if prev_audio_pos > 0 and remaining <= NEAR_END_THRESHOLD:
                        log(
                            f"Skipping replay: {remaining:.1f}s remaining "
                            f"(threshold {NEAR_END_THRESHOLD}s), "
                            f"position {prev_audio_pos:.1f}s / {wav_duration:.1f}s"
                        )
                        clear_current_message()
                        audio_file.unlink(missing_ok=True)
                        _outcome(interrupted, "played", played_s=round(prev_audio_pos, 1), near_end=True)
                        JOBS.update(i_job_id, state="done")
                        continue

                    # Resume with rewind (scaled to playback speed)
                    play_file = audio_file
                    rw = rewind_amount(i_speed, i_speed_method)
                    resume_from = max(0.0, prev_audio_pos - rw)
                    if resume_from > 0:
                        trimmed = audio_file.with_name(f"tts_queue_{session_id}_trim.wav")
                        if trim_wav(audio_file, trimmed, resume_from):
                            log(
                                f"Resuming from {resume_from:.1f}s "
                                f"(was at {prev_audio_pos:.1f}s, "
                                f"rewound {rw:.1f}s wav-time = "
                                f"{resume_rewind_seconds()}s real)"
                            )
                            play_file = trimmed
                        else:
                            log("Trim failed, replaying from start")
                            resume_from = 0.0
                    else:
                        log(
                            f"Replaying interrupted message from start: "
                            f"{interrupted.get('text', '')[:50]}..."
                        )

                    write_playback_state(current_message=interrupted)
                    JOBS.update_live(
                        i_job_id,
                        state="playing",
                        started_at=time.time(),
                        offset_ms=to_playback_ms(resume_from, i_speed, i_speed_method),
                    )
                    with volume.raised(interrupted.get("volume"), log):
                        if i_speed_method == "playback":
                            _, was_killed, elapsed = daemon_play_audio(play_file, i_speed, i_job_id)
                        else:
                            _, was_killed, elapsed = daemon_play_audio(play_file, job_id=i_job_id)

                    audio_file.unlink(missing_ok=True)
                    if play_file != audio_file:
                        play_file.unlink(missing_ok=True)

                    if JOBS.state(i_job_id) == "cancelled":
                        _outcome(interrupted, "cancelled", played_s=round(elapsed, 1))
                        clear_current_message()
                    elif was_killed:
                        # Accumulate position: where we resumed + how far we got
                        new_pos = resume_from + calculate_audio_position(
                            elapsed, i_speed, i_speed_method
                        )
                        interrupted["audio_position"] = new_pos
                        write_playback_state(current_message=interrupted)
                        JOBS.update(
                            i_job_id,
                            state="paused",
                            position_ms=to_playback_ms(new_pos, i_speed, i_speed_method),
                        )
                        log(f"Interrupted again at audio position {new_pos:.1f}s")
                        continue
                    else:
                        _outcome(interrupted, "played", played_s=round(elapsed, 1), resumed_from=round(resume_from, 1))
                        clear_current_message()
                        JOBS.update(i_job_id, state="done")
                else:
                    _outcome(interrupted, "failed", audio_last_error() or "synthesis failed", resumed=True)
                    clear_current_message()
                    JOBS.update(i_job_id, state="failed")
                continue

            # Get pending messages
            prefetch.discard_if_gone()
            messages = play_order(queued)  # the interrupted branch above always continues
            if not messages:
                idle(poll_interval)
                continue

            msg = messages[0]
            _speaking(msg)
            msg_file = msg["_file"]
            if not msg_file.exists():
                continue  # flushed (a bridge /stop) since this pass's scan; the next pass rescans

            # Control messages
            if msg.get("type") == "control":
                handle_control_message(msg)
                msg_file.unlink(missing_ok=True)
                continue

            if muted_at_play(msg):
                log(f"Muted, so not spoken: {msg.get('session_id')} ({msg.get('id')})")
                _outcome(msg, "dropped", "muted")
                msg_file.unlink(missing_ok=True)
                continue

            if not text_of(msg).strip():
                log(f"Empty message from {msg.get('project', 'unknown')}, skipping")
                _outcome(msg, "dropped", "empty")
                msg_file.unlink(missing_ok=True)
                JOBS.update(
                    msg.get("id") if msg.get("source") else None, state="failed", error="empty text"
                )
                continue

            # The pause check at the top of this pass came before this message
            # existed. The watcher's hold and a hook's message land in the same
            # instant (2026-10-01: a message spoke 0.2 s into a fresh mic pause),
            # so look again now that the message is picked; the next pass holds it.
            if held_now():
                continue

            msg_claim = claim_message(msg)
            if msg_claim is None:
                msg_file.unlink(missing_ok=True)
                continue
            unplayed_claim = msg_claim
            if msg.get("summon") and msg.get("source") and msg.get("id") and JOBS.get(str(msg["id"])) is None:
                # Written by the CLI in another process, so no bridge made its job; the job is
                # what lets the pause hotkey stop this one read and leave the hold in place.
                JOBS.create(str(msg["id"]), source=str(msg["source"]), project=msg.get("project", ""), lane=NOW_LANE)

            # The message after the one that just played may be synthesized already.
            taken = prefetch.take(msg_file)
            if taken is not None:
                p, ok, marks = taken
                prefetched = True
            else:
                p = prepare_message(msg, raw_config)
                ok, marks, prefetched = False, None, False
            session_id, project, text, persona = p.session_id, p.project, p.text, p.persona
            persona_config, job_id, want_marks, tone = (
                p.persona_config,
                p.job_id,
                p.want_marks,
                p.tone,
            )
            audio_file, speed, speed_method = p.audio_file, p.speed, p.speed_method
            effective_speed, effective_speed_method = p.effective_speed, p.effective_speed_method
            voice_kokoro, voice_kokoro_blend = p.voice_kokoro, p.voice_kokoro_blend
            voice_mlx, speaker_mlx, lang_mlx = p.voice_mlx, p.speaker_mlx, p.lang_mlx
            current_msg_info, speaker_key = p.current_msg_info, p.speaker_key
            # The line `daemon stats` counts messages by; the bracket says which
            # voice is about to play, so the log can answer that without an ear.
            log(f"Speaking for {project} [{persona}, {p.voice_label}]: {text[:50]}...")

            # Sentence streaming: first audio after the first sentence, pause on a
            # sentence boundary. Pages asking for marks keep the one-piece path,
            # since marks need the whole WAV before playback starts.
            if speech_unit() == "sentence" and not want_marks:
                with volume.raised(msg.get("volume"), log):
                    play_summon_sound(msg, raw_config, job_id)
                    if last_speaker and last_speaker != speaker_key:
                        speaker_transition(
                            config["speaker_transition"],
                            last_speaker,
                            speaker_key,
                            project,
                            persona,
                            speed,
                            speed_method,
                            who=speaker_line(current_msg_info),
                        )
                    last_speaker = speaker_key
                    current_msg_info["tone"] = tone.name
                    if prefetched:
                        audio_file.unlink(missing_ok=True)  # speech_unit changed under us; stream anew

                    stream_message(
                        current_msg_info,
                        sentence_generator(
                            persona,
                            voice_kokoro=voice_kokoro,
                            voice_kokoro_blend=voice_kokoro_blend,
                            tone=tone,
                            voice_mlx=voice_mlx,
                            speaker_mlx=speaker_mlx,
                            lang_mlx=lang_mlx,
                        ),
                        msg_file=msg_file,
                    )
                unplayed_claim = None
                msg_claim.refresh(spoken.DAEMON_MIN_TTL_S)
                continue

            if prefetched and not ok:
                log(
                    f"Prefetch of {project} failed ({audio_last_error()}); synthesizing it now",
                    "WARN",
                )
                prefetched = False
            # On deck before synthesis, as in stream_message: a hotkey press during it must
            # find the click it is stopping (state.click_read_through_hold), not release all.
            write_playback_state(current_message=current_msg_info)
            if not prefetched:
                if not JOBS.update_live(job_id, state="synthesizing"):
                    log(f"Cancelled by bridge before speaking: {project}")
                    clear_current_message()
                    msg_file.unlink(missing_ok=True)
                    continue
                ok, marks = synthesize_prepared(p)
            if not ok:
                log(
                    f"Failed to generate speech for message from {project}: {audio_last_error()}",
                    "ERROR",
                )
                clear_current_message()
                audio_file.unlink(missing_ok=True)
                msg_file.unlink(missing_ok=True)
                unplayed_claim = None
                msg_claim.release()  # nothing played: a replay of it may speak
                JOBS.update(job_id, state="failed", error=audio_last_error())
                continue
            if marks is not None:
                JOBS.update(job_id, marks=marks)

            # Synthesis took time, and a pause that landed meanwhile holds the
            # message before any audio starts, the way a pause during playback
            # does: it comes back as the interrupted message at 0.0 s. Checked
            # before the speaker transition, which speaks too.
            if JOBS.state(job_id) == "cancelled":
                # Stopped while it synthesized; a pause now must not revive it.
                log(f"Cancelled by bridge before speaking: {project}")
                clear_current_message()
                audio_file.unlink(missing_ok=True)
                msg_file.unlink(missing_ok=True)
                continue
            if held_now():
                audio_file.unlink(missing_ok=True)
                current_msg_info["audio_position"] = 0.0
                write_playback_state(current_message=current_msg_info)
                JOBS.update(job_id, state="paused", position_ms=0)
                log(f"Paused before playback of {project}; will resume on unpause")
                msg_file.unlink(missing_ok=True)
                continue

            # A summon opens with its sound, before the speaker line, as in the sentence path.
            if msg.get("summon"):
                with volume.raised(msg.get("volume"), log):
                    play_summon_sound(msg, raw_config, job_id)

            # Speaker transition
            if last_speaker and last_speaker != speaker_key:
                speaker_transition(
                    config["speaker_transition"],
                    last_speaker,
                    speaker_key,
                    project,
                    persona,
                    speed,
                    speed_method,
                    who=speaker_line(current_msg_info),
                )
            last_speaker = speaker_key

            # Start on the message after this one now, so it is ready the moment this
            # one ends instead of costing its synthesis time at the boundary. After the
            # speaker transition: an announce is synthesized on this thread and must
            # not race the prefetch for a model worker.
            if config.get("prefetch_next", True):
                now_state = read_playback_state()
                nxt = next_speakable(
                    play_order([m for m in get_queue_messages() if _may_play(now_state, m)]),
                    msg_file,
                )
                if nxt is not None and (speech_unit() != "sentence" or nxt.get("want_marks")):
                    prefetch.start(prepare_message(nxt, raw_config))

            write_playback_state(current_message=current_msg_info)

            # Save WAV to speech history before playback
            save_speech_wav(
                audio_file,
                session_id=session_id,
                project=project,
                persona=persona,
                text=text,
                speed=effective_speed,
                tone=tone.name,
                ledger_id=str(msg.get("id") or ""),
            )

            wav_duration = get_wav_duration(audio_file)

            JOBS.update_live(
                job_id,
                state="playing",
                started_at=time.time(),
                offset_ms=0,
                speed=effective_speed,
                duration_ms=to_playback_ms(wav_duration, effective_speed, effective_speed_method),
            )
            with volume.raised(msg.get("volume"), log):
                if effective_speed_method == "playback":
                    _, was_killed, elapsed = daemon_play_audio(audio_file, effective_speed, job_id)
                else:
                    _, was_killed, elapsed = daemon_play_audio(audio_file, job_id=job_id)
            # The TTL counts from the end of playback: the loop dequeues one message at a time,
            # so a double queued while this one played is picked only now. Measured from the
            # claim, max(30 s, duration) would let it through after any synthesis delay.
            unplayed_claim = None
            msg_claim.refresh(max(spoken.DAEMON_MIN_TTL_S, wav_duration))

            audio_file.unlink(missing_ok=True)

            if JOBS.state(job_id) == "cancelled":
                log(f"Cancelled by bridge: {project}")
                _outcome(msg, "cancelled", played_s=round(elapsed, 1))
                clear_current_message()
                msg_file.unlink(missing_ok=True)
            elif was_killed:
                audio_pos = calculate_audio_position(elapsed, effective_speed, effective_speed_method)
                remaining = wav_duration - audio_pos
                if elapsed >= BARELY_STARTED_S and remaining <= NEAR_END_THRESHOLD:
                    log(f"Interrupted near end ({remaining:.1f}s remaining), skipping replay")
                    _outcome(msg, "played", played_s=round(audio_pos, 1), near_end=True)
                    clear_current_message()
                    msg_file.unlink(missing_ok=True)
                    JOBS.update(job_id, state="done")
                    continue
                current_msg_info["audio_position"] = audio_pos
                write_playback_state(current_message=current_msg_info)
                JOBS.update(
                    job_id,
                    state="paused",
                    position_ms=to_playback_ms(audio_pos, effective_speed, effective_speed_method),
                )
                log(
                    f"Message interrupted at {audio_pos:.1f}s / {wav_duration:.1f}s, "
                    f"will resume on unpause"
                )
                msg_file.unlink(missing_ok=True)
                continue
            else:
                _outcome(msg, "played", played_s=round(elapsed, 1))
                clear_current_message()
                msg_file.unlink(missing_ok=True)
                JOBS.update(job_id, state="done")

        except KeyboardInterrupt:
            log("Received interrupt, shutting down...")
            break
        except Exception as e:
            log(f"Error in daemon loop: {e}", "ERROR")
            if unplayed_claim is not None:
                # Never played, and its file is still queued: the next pass plays it from there,
                # so the on-deck copy (written before synthesis) must not replay it as well.
                clear_current_message()
                unplayed_claim.release()
            time.sleep(1)

    prefetch.discard()  # a synthesis for a message nobody will play now; its WAV goes too
    if mic_watcher:
        mic_watcher.stop()
    if output_watch:
        output_watch.stop()
    if meeting_watch:
        meeting_watch.stop()  # the hold stays in playback.json for the next daemon's watch
    reel_watch.stop()
    if handy_analyzer:
        handy_analyzer.stop()
    if bridge:
        bridge.stop()
    log("Shutting down gracefully...")
    if not _shutdown_by_signal:
        speak_announcement("Voice daemon shutting down. Catch you later.")
    clear_heartbeat()
    clear_own_pid()
    release_lock()
    log("Daemon stopped")


# --- Daemon Management ---


def service_path_env(claude_tts_bin: str) -> str:
    """PATH for the service: tool bins first, then the usual system dirs."""
    dirs = [str(Path(claude_tts_bin).parent)]
    piper = shutil.which("piper")
    if piper:
        dirs.append(str(Path(piper).parent))
    dirs += ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    return ":".join(dict.fromkeys(dirs))


def start_daemon(lockpick: bool = False) -> bool:
    """Start the daemon in background via double-fork. Returns True on success."""
    if not lockpick:
        running, pid = is_daemon_running()
        if running:
            print(f"Daemon already running (PID: {pid})")
            print("Use --lockpick to force takeover")
            return False

    try:
        pid = os.fork()
        if pid > 0:
            time.sleep(0.5)
            running, child_pid = is_daemon_running()
            if running:
                print(f"Daemon started (PID: {child_pid})")
                return True
            else:
                print("Daemon failed to start. Check ~/.claude-tts/daemon.log")
                return False
    except OSError as e:
        print(f"Fork failed: {e}")
        return False

    # Child: become session leader
    os.setsid()

    # Second fork to prevent zombie
    try:
        pid = os.fork()
        if pid > 0:
            os._exit(0)
    except OSError:
        os._exit(1)

    os.chdir("/")
    os.umask(0)

    sys.stdin = open(os.devnull)
    sys.stdout = open(os.devnull, "w")
    sys.stderr = open(os.devnull, "w")

    TTS_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    write_pid()

    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    import atexit

    atexit.register(clear_pid)

    global _daemon_mode
    _daemon_mode = True

    daemon_loop(lockpick=lockpick)
    return True


def stop_daemon() -> bool:
    """Stop the daemon gracefully. Returns True on success.

    Graceful above all (JMO, 2026-09-29): a daemon that is speaking finishes
    the message, however long that takes, so nobody loses their place and no
    two voices overlap. The wait is bounded only while the daemon is idle:
    STOP_IDLE_GRACE_S of not playing and still not exiting means it is stuck,
    and then it is killed along with any player it left behind.
    """
    running, pid = is_daemon_running()
    if not running:
        print("Daemon is not running")
        return False

    if pid is None:
        # Alive by its heartbeat, but neither the pid file nor the lock file names a process
        # this one can signal: a sandbox sharing the directory, or both markers gone. Say so;
        # an assert here crashed `daemon restart` for a day and a half (2026-10-09, 9.51.1).
        age = heartbeat_age()
        print(
            "Daemon is running (heartbeat "
            f"{'unreadable' if age is None else f'{age:.0f}s old'}) but its pid is not visible "
            "from here; stop it on the machine that runs it"
        )
        return False

    if pid_is_daemon(pid) is False:
        # A pid file a reboot left behind names someone else's process now; SIGTERM and then
        # SIGKILL to it would hit an unrelated program (Haley, 2026-11-04).
        print(f"PID {pid} is not a claude-tts daemon by its command line; not signalling it")
        return False

    try:
        os.kill(pid, signal.SIGTERM)
        idle_since: float | None = None
        started = time.monotonic()
        last_note = started
        while True:
            time.sleep(0.1)
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                clear_pid()
                print("Daemon stopped gracefully")
                return True
            now = time.monotonic()
            player_pid = read_playback_state().get("audio_pid")
            speaking = isinstance(player_pid, int) and player_pid > 0 and pid_alive(player_pid)
            if speaking:
                idle_since = None
                if now - last_note >= 3:
                    print(f"  Waiting for the current message to finish... ({now - started:.0f}s)")
                    last_note = now
                continue
            idle_since = idle_since if idle_since is not None else now
            if now - last_note >= 3:
                print(f"  Waiting for daemon to exit... ({now - started:.0f}s)")
                last_note = now
            if now - idle_since >= STOP_IDLE_GRACE_S:
                break

        print("Daemon is not speaking and did not exit, forcing...")
        player_pid = read_playback_state().get("audio_pid")
        if pid_is_daemon(pid) is False:
            print(f"PID {pid} is no longer a claude-tts daemon; not killing it")
            clear_pid()
            return False
        os.kill(pid, signal.SIGKILL)
        if kill_orphan_player(player_pid):
            print(f"Stopped its player too (PID {player_pid})")
        clear_pid()
        clear_heartbeat()
        print("Daemon killed")
        return True
    except ProcessLookupError:
        clear_pid()
        print("Daemon was not running")
        return False
    except PermissionError:
        print(f"Permission denied to stop daemon (PID: {pid})")
        return False


def daemon_status() -> None:
    """Print daemon status."""
    running, pid = is_daemon_running()

    if running:
        print(f"Daemon is running (PID: {pid})")
        messages = get_queue_messages()
        print(f"Queue depth: {len(messages)}")
        if messages:
            print("Pending messages:")
            for msg in messages[:5]:
                project = msg.get("project", "unknown")
                text = msg.get("text", "")[:40]
                print(f"  - {project}: {text}...")
            if len(messages) > 5:
                print(f"  ... and {len(messages) - 5} more")
    else:
        print("Daemon is not running")

    if LOG_FILE.exists():
        print(f"\nRecent log ({LOG_FILE}):")
        try:
            lines = LOG_FILE.read_text().strip().split("\n")
            for line in lines[-5:]:
                print(f"  {line}")
        except Exception:
            pass


def run_foreground(lockpick: bool = False) -> bool:
    """Run the daemon in this process (launchd and systemd do this); False when it refused.

    The refusal is a failure to the caller, exit 1: launchd's KeepAlive is SuccessfulExit
    false, so a refusal that exited 0 was never retried, and a daemon that refused over a
    stale pid stayed down from an 11:20 boot until a hand kickstart (2026-11-04).
    """
    if not lockpick:
        running, pid = is_daemon_running()
        if running:
            print(f"Background daemon is running (PID: {pid})")
            print("Stop it first with: claude-tts daemon stop")
            print("Or use --lockpick to force takeover")
            log(f"Foreground start refused: a daemon is running (PID: {pid})", "WARN")
            return False

    print("Running in foreground (Ctrl+C to stop)...")
    print(f"Queue directory: {msgqueue.QUEUE_DIR}")
    print()

    global _daemon_mode
    _daemon_mode = False

    try:
        daemon_loop(lockpick=lockpick)
    except KeyboardInterrupt:
        print("\nStopped")
    return True


def daemon_restart(lockpick: bool = False) -> bool:
    """Restart the daemon (stop then start); True when the new daemon is up.

    A stop that fails ends the restart with False, and no start is attempted: a start next to
    a daemon that is still running says "already running" and would have reported the old
    daemon as the new one (every `just up` from 9.49.3 to 9.51.0 did, 2026-10-09).
    """
    running, _ = is_daemon_running()
    if running:
        print("Stopping daemon...")
        if not stop_daemon():
            print("Restart abandoned: the running daemon was not stopped")
            return False
    return start_daemon(lockpick=lockpick)


def _log_parts(line: str) -> tuple[str, str] | None:
    """(timestamp, message) from a daemon log line, or None for a line without the stamp."""
    if len(line) < 22 or line[0] != "[" or line[20] != "]":
        return None
    rest = line[22:]
    if rest.startswith("["):
        _, _, rest = rest.partition("] ")
    return line[1:20], rest


def _collapse_digits(text: str) -> str:
    out: list[str] = []
    in_digits = False
    for ch in text:
        if ch.isdigit():
            if not in_digits:
                out.append("N")
            in_digits = True
        else:
            in_digits = False
            out.append(ch)
    return "".join(out)


def log_stats(lines: Iterable[str]) -> dict:
    """Digest of the daemon log: messages, first-audio latency, pauses, errors, line kinds.

    First-audio latency is the gap from "Speaking for" to the next "Audio started" or
    "Sentence stream: first audio", which is the delay the listener feels. Line kinds are
    the messages with digit runs collapsed to N, ranked by count, so log noise stands out.
    """
    count = 0
    first: str | None = None
    last: str | None = None
    messages = streams = mic_pauses = missed_starts = errors = stale = stale_held = spared = duplicates = 0
    pending: datetime | None = None
    gaps: list[float] = []
    kinds: dict[str, int] = {}
    for line in lines:
        count += 1
        parts = _log_parts(line)
        if parts is None:
            continue
        stamp, msg = parts
        first = first or stamp
        last = stamp
        kinds[_collapse_digits(msg)[:60]] = kinds.get(_collapse_digits(msg)[:60], 0) + 1
        if "[ERROR]" in line[:30]:
            errors += 1
        if msg.startswith("Speaking for "):
            messages += 1
            pending = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        elif msg.startswith("Sentence stream: first audio"):
            streams += 1
            if pending is not None:
                gaps.append(
                    (datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S") - pending).total_seconds()
                )
                pending = None
        elif msg.startswith("Audio started") and pending is not None:
            gaps.append((datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S") - pending).total_seconds())
            pending = None
        elif msg.startswith("Mic watcher: paused"):
            mic_pauses += 1
        elif msg.startswith("Mic watcher: missed start:"):
            missed_starts += 1
        elif msg.startswith("Dropped stale message "):
            stale += 1
            stale_held += msg.endswith("under a hold")
        elif msg.startswith("Kept message ") and "through a recording" in msg:
            spared += 1
        elif msg.startswith("Duplicate dropped:"):
            duplicates += 1
    gaps.sort()

    def pick(p: float) -> float:
        return gaps[min(len(gaps) - 1, int(p * len(gaps)))] if gaps else 0.0

    return {
        "lines": count,
        "first": first,
        "last": last,
        "messages": messages,
        "streams": streams,
        "mic_pauses": mic_pauses,
        "missed_starts": missed_starts,
        "errors": errors,
        "stale_dropped": stale,
        "stale_dropped_held": stale_held,
        "spared_by_recording": spared,
        "duplicates": duplicates,
        "latency": {
            "n": len(gaps),
            "median": pick(0.5),
            "p90": pick(0.9),
            "max": gaps[-1] if gaps else 0.0,
        },
        "kinds": sorted(((n, k) for k, n in kinds.items()), reverse=True)[:8],
    }


def format_log_stats(stats: dict, name: str, size_bytes: int) -> str:
    """The digest as a short report."""
    size = (
        f"{size_bytes / 1024:.1f} KB"
        if size_bytes < 1024 * 1024
        else f"{size_bytes / 1024 / 1024:.1f} MB"
    )
    span = f", {stats['first']} to {stats['last']}" if stats["first"] else ""
    lat = stats["latency"]
    out = [
        f"{name}: {stats['lines']} lines, {size}{span}",
        f"messages spoken: {stats['messages']}   streamed: {stats['streams']}   "
        f"mic pauses: {stats['mic_pauses']} (missed starts: {stats.get('missed_starts', 0)})   errors: {stats['errors']}   "
        f"stale dropped: {stats.get('stale_dropped', 0)} ({stats.get('stale_dropped_held', 0)} under a hold)   "
        f"kept through a recording: {stats.get('spared_by_recording', 0)}",
        f"duplicates dropped: {stats.get('duplicates', 0)}",
        f"queue to first audio: median {lat['median']:.1f}s  p90 {lat['p90']:.1f}s  "
        f"max {lat['max']:.1f}s  (n={lat['n']})",
        "line kinds:",
    ]
    out += [f"  {n:>6}  {k}" for n, k in stats["kinds"]]
    return "\n".join(out)


def print_log_stats() -> None:
    """`claude-tts daemon stats`: the digest of the current daemon log."""
    if not LOG_FILE.exists():
        print(f"No log file found at {LOG_FILE}")
        return
    with open(LOG_FILE, errors="replace") as f:
        stats = log_stats(f.read().splitlines())
    print(format_log_stats(stats, LOG_FILE.name, LOG_FILE.stat().st_size))


def show_logs(follow: bool = False) -> None:
    """Show daemon log file."""
    if not LOG_FILE.exists():
        print(f"No log file found at {LOG_FILE}")
        return

    if follow:
        try:
            subprocess.run(["tail", "-F", str(LOG_FILE)])
        except KeyboardInterrupt:
            pass
    else:
        try:
            lines = LOG_FILE.read_text().strip().split("\n")
            for line in lines[-50:]:
                print(line)
        except Exception as e:
            print(f"Error reading log: {e}")


def install_service() -> None:
    """Install the daemon as a system service (launchd/systemd)."""
    from claude_code_tts.audio import detect_platform

    plat = detect_platform()
    if plat == "macos":
        _install_launchd()
    elif plat in ("linux", "wsl"):
        _install_systemd()
    else:
        print(f"Unsupported platform: {plat}")


def _install_launchd() -> None:
    """Install launchd plist for macOS."""

    claude_tts_bin = shutil.which("claude-tts")
    if not claude_tts_bin:
        print("claude-tts not found on PATH")
        print("Install with: uv tool install claude-code-tts")
        return

    plist_dir = Path.home() / "Library" / "LaunchAgents"
    plist_dir.mkdir(parents=True, exist_ok=True)
    plist_path = plist_dir / "com.claude-tts.daemon.plist"

    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.claude-tts.daemon</string>
  <key>ProgramArguments</key>
  <array>
    <string>{claude_tts_bin}</string>
    <string>daemon</string>
    <string>foreground</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>{service_path_env(claude_tts_bin)}</string>
    <key>HOME</key>
    <string>{Path.home()}</string>
  </dict>
  <key>StandardOutPath</key>
  <string>{LOG_FILE}</string>
  <key>StandardErrorPath</key>
  <string>{LOG_FILE}</string>
</dict>
</plist>
"""
    plist_path.write_text(plist)
    print(f"Installed launchd plist: {plist_path}")
    print("")
    print("To load:")
    print(f"  launchctl load {plist_path}")
    print("To unload:")
    print(f"  launchctl unload {plist_path}")


def _install_systemd() -> None:
    """Install systemd user service for Linux."""

    claude_tts_bin = shutil.which("claude-tts")
    if not claude_tts_bin:
        print("claude-tts not found on PATH")
        print("Install with: uv tool install claude-code-tts")
        return

    service_dir = Path.home() / ".config" / "systemd" / "user"
    service_dir.mkdir(parents=True, exist_ok=True)
    service_path = service_dir / "claude-tts-daemon.service"

    unit = f"""[Unit]
Description=Claude Code TTS Daemon
After=default.target

[Service]
Environment=PATH={service_path_env(claude_tts_bin)}
ExecStart={claude_tts_bin} daemon foreground
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""
    service_path.write_text(unit)
    print(f"Installed systemd service: {service_path}")
    print("")
    print("To enable and start:")
    print("  systemctl --user daemon-reload")
    print("  systemctl --user enable --now claude-tts-daemon")
