"""Loopback HTTP bridge: lets a browser page hand text to the queue daemon.

The daemon has always been fed by files: hooks write JSON into ~/.claude-tts/queue
and the daemon loop plays them in order. A page running in a browser cannot write
files, so this module gives it a small HTTP surface on 127.0.0.1 that does the
same thing a hook does (writes a queue file) and reads back a job registry the
daemon loop keeps as each message moves from queued to playing to done.

It is off by default. It runs as a thread inside the daemon process, next to the
mic watcher and the Handy analyzer; the daemon loop itself never touches a socket.
Every request needs a bearer token from ~/.claude-tts/http-token, even on loopback,
so a random tab cannot make the house voice speak.

Timing: a page that highlights words as they are spoken asks for marks. The daemon
synthesizes the text sentence by sentence, measures each WAV, and concatenates
them, so sentence boundaries are exact. Word positions inside a sentence are
proportional to character count and are labelled "estimated". That works for
every backend (Piper, Kokoro, sherpa) without needing phoneme timing from any.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
import wave
from collections.abc import Callable
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from claude_code_tts import __version__, msgqueue, reel
from claude_code_tts.config import TTS_CONFIG_DIR, load_raw_config, session_read, voice_lock
from claude_code_tts.config import voice_marks as config_voice_marks
from claude_code_tts.state import (
    click_read_through_hold,
    describe_pause_source,
    in_meeting,
    may_play,
    room_tag,
    stop_read,
    write_playback_state,
)

TOKEN_FILE = TTS_CONFIG_DIR / "http-token"
DEFAULT_PORT = 7457
DEFAULT_BIND = "127.0.0.1"
JOB_TTL_SECONDS = 300
MAX_BODY_BYTES = 256 * 1024
DEFAULT_MAX_CHARS = 10000
DROP_WAIT_S = 5.0

JOB_STATES = ("queued", "synthesizing", "playing", "paused", "done", "cancelled", "failed")


# --- Config and token ---


def get_http_config() -> dict:
    """The "http" block of config.json with defaults filled in."""
    defaults: dict[str, Any] = {
        "enabled": False,
        "port": DEFAULT_PORT,
        "bind": DEFAULT_BIND,
        "allowed_origins": [],
    }
    return {**defaults, **load_raw_config().get("http", {})}


def read_token() -> str | None:
    """Return the bearer token if one exists."""
    try:
        token = TOKEN_FILE.read_text().strip()
    except OSError:
        return None
    return token or None


def ensure_token() -> str:
    """Return the bearer token, creating it (mode 600) on first use."""
    token = read_token()
    if token:
        return token
    TTS_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(str(TOKEN_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    os.chmod(TOKEN_FILE, 0o600)
    return token


# --- Job registry (shared between the daemon loop and the HTTP thread) ---


class JobRegistry:
    """Per-message state the daemon loop writes and the HTTP thread reads.

    Only messages that arrived through the bridge (they carry a "source")
    are tracked. Finished jobs stay readable for JOB_TTL_SECONDS so a page
    that polls slowly still sees the final state.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._cancel: set[str] = set()

    def create(self, job_id: str, **fields: Any) -> dict:
        now = time.time()
        job = {"id": job_id, "state": "queued", "created_at": now, "updated_at": now, **fields}
        with self._lock:
            self._jobs[job_id] = job
        return dict(job)

    def by_source(self, source: str) -> list[dict]:
        """Every job this source still has on record, oldest first."""
        with self._lock:
            jobs = [dict(j) for j in self._jobs.values() if j.get("source") == source]
        jobs.sort(key=lambda j: j.get("created_at", 0.0))
        return jobs

    def update(self, job_id: str | None, **fields: Any) -> None:
        if not job_id:
            return
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.update(fields)
            job["updated_at"] = time.time()

    def update_live(self, job_id: str | None, **fields: Any) -> bool:
        """Update a job unless a /stop already cancelled it; False if it did.

        The daemon marks a job playing just before it starts a player. A /stop
        that found no player marks it cancelled; a plain update in between would
        write over that and speak a message the listener stopped.
        """
        if not job_id:
            return True
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return True
            if job.get("state") == "cancelled":
                return False
            job.update(fields)
            job["updated_at"] = time.time()
            return True

    def cancelled(self, job_id: str | None) -> bool:
        """True if a cancel was requested (consumed here) or the job is marked cancelled.

        A /stop asks for a cancel when it sees a player and marks the job
        cancelled when it does not; it reads the player pid first, so a player
        the daemon starts in between gets the mark, not the request.
        """
        if self.take_cancel(job_id):
            return True
        return self.state(job_id) == "cancelled"

    def advance(self, job_id: str | None, *, when: str, to: str) -> bool:
        """Move a job to `to` only if it is in state `when`; True if it moved.

        A prefetch marks a job synthesizing before its turn; a /stop that
        cancelled it in between must win, so the move is a compare-and-set.
        """
        if not job_id:
            return False
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.get("state") != when:
                return False
            job["state"] = to
            job["updated_at"] = time.time()
            return True

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def state(self, job_id: str | None) -> str | None:
        if not job_id:
            return None
        job = self.get(job_id)
        return job["state"] if job else None

    def request_cancel(self, job_id: str) -> None:
        with self._lock:
            self._cancel.add(job_id)

    def take_cancel(self, job_id: str | None) -> bool:
        """True once if a cancel was requested for this job; clears the request."""
        if not job_id:
            return False
        with self._lock:
            if job_id in self._cancel:
                self._cancel.discard(job_id)
                return True
            return False

    def evict_finished(self, ttl: float = JOB_TTL_SECONDS) -> int:
        cutoff = time.time() - ttl
        removed = 0
        with self._lock:
            for job_id in list(self._jobs):
                job = self._jobs[job_id]
                if job["state"] in ("done", "cancelled", "failed") and job["updated_at"] < cutoff:
                    del self._jobs[job_id]
                    self._cancel.discard(job_id)
                    removed += 1
        return removed


JOBS = JobRegistry()


# --- Queue side ---

# A session a bridge client speaks for: owner--house--room, the shape a room's
# CLAUDE_TTS_SESSION has; words of letters, digits and _, joined by single dashes, so
# nothing in it can name a path.
SESSION_RE = re.compile(r"\w+(?:-\w+)*(?:--\w+(?:-\w+)*){1,4}", re.ASCII)
# A request's own speed: the range `claude-tts speed` accepts for a persona.
SPEED_MIN, SPEED_MAX = 0.5, 4.0


def own_room_persona(config: dict, session: str) -> str | None:
    """The room's own configured persona, or None when the room has none.

    The session file's persona, else project_personas for the session. A choice that names
    no persona in the config counts as none. A request with `room_voice` speaks in this and
    nothing else (9.86.0).
    """
    personas = config.get("personas", {})
    if session:
        for candidate in (session_read(session).get("persona"), config.get("project_personas", {}).get(session)):
            if candidate and candidate in personas:
                return str(candidate)
    return None


def room_persona(config: dict, session: str) -> str:
    """The persona a request with none speaks in: the room's own, as a hook would pick it.

    The room's own (own_room_persona), else active_persona, the order load_config uses for a
    hook. A room's choice that names no persona in the config is passed over rather than
    refused: the room cannot fix the config, and its speech should still reach the queue.
    """
    own = own_room_persona(config, session)
    return own if own is not None else str(config.get("active_persona", "claude-prime"))


def write_bridge_message(
    text: str,
    *,
    persona: str,
    persona_config: dict,
    source: str,
    label: str = "",
    want_marks: bool = False,
    lane: str = "",
    session: str = "",
    name: str = "",
    speed: float | None = None,
) -> dict:
    """Write a queue file the way a hook does, tagged with its source.

    session_id is "browser" and project is "<source>:<label>", so the daemon's
    speaker-transition chime fires when a room and the page interleave. A client that
    speaks for a room gives `session` (owner--house--room) and `name`: the message then
    takes that room's place, so it says "<name> of House <house>, in room <room>" and a
    hold's --let names it like any room. lane "background" lets every other message go
    first, and lane "now" goes before everything (see msgqueue.play_order); the caller
    tells the daemon a now block is waiting. speed, when given, replaces the persona's for
    this message only; the persona's speed_method still says how it is applied.
    """
    project = f"{source}:{label}" if label else source
    fields = {
        "session_id": session or "browser",
        "project": project,
        "text": text,
        "persona": persona,
        "speed": persona_config.get("speed", 2.0) if speed is None else speed,
        "speed_method": persona_config.get("speed_method", "playback"),
        "source": source,
        "want_marks": bool(want_marks),
    }
    if lane:
        fields["lane"] = lane
    if name:
        fields["name"] = name
    _, message = msgqueue.write_message(fields)
    JOBS.create(message["id"], source=source, project=project, persona=persona, lane=lane)
    return message


def flush_source(source: str) -> int:
    """Delete queued (not yet playing) messages from one source. Returns the count."""
    removed = msgqueue.remove_source(source)
    for msg in removed:
        JOBS.update(msg.get("id"), state="cancelled", position_ms=0)
    return len(removed)


# --- Marks: sentence-exact, word-estimated timing ---

# Terminal punctuation, optionally followed by one closing quote or bracket, then
# whitespace. Two fixed-width lookbehinds because Python's re allows no other kind.
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+|(?<=[.!?…][\"')\]])\s+")


def split_sentences(text: str) -> list[str]:
    """Split prose into sentences on terminal punctuation followed by whitespace."""
    parts = [p.strip() for p in _SENTENCE_END.split(text.strip())]
    parts = [p for p in parts if p]
    return parts or [text.strip()]


_WORD = re.compile(r"\S+")


def build_marks(
    sentences: list[str],
    durations_s: list[float],
    *,
    text: str = "",
    sentence_timing: str = "exact",
) -> dict:
    """Turn per-sentence durations (already in playback time) into marks.

    Words inside a sentence get a share of its duration proportional to their
    character count, so a long word is highlighted longer than a short one.
    Every entry carries "c", the character offset of that sentence or word in
    the submitted text, so a page that spoke a transformed copy (abbreviations
    expanded, "#339" read as "issue 339") can map back by offset rather than by
    counting words. Pass the original text; without it offsets are relative to
    the sentences joined by single spaces.
    """
    source = text if text else " ".join(sentences)
    out_sentences: list[dict] = []
    out_words: list[dict] = []
    cursor = 0.0
    search_from = 0
    for i, (sentence, dur) in enumerate(zip(sentences, durations_s, strict=True)):
        start = cursor
        end = cursor + dur
        s_off = source.find(sentence, search_from)
        if s_off < 0:
            s_off = search_from
        search_from = s_off + len(sentence)
        out_sentences.append(
            {
                "i": i,
                "c": s_off,
                "start_ms": round(start * 1000),
                "end_ms": round(end * 1000),
                "text": sentence,
            }
        )
        matches = list(_WORD.finditer(sentence))
        total_chars = sum(len(m.group()) for m in matches) or 1
        w_cursor = start
        for m in matches:
            w = m.group()
            w_dur = dur * len(w) / total_chars
            out_words.append(
                {
                    "s": i,
                    "c": s_off + m.start(),
                    "start_ms": round(w_cursor * 1000),
                    "end_ms": round((w_cursor + w_dur) * 1000),
                    "text": w,
                }
            )
            w_cursor += w_dur
        cursor = end
    return {
        "sentence_timing": sentence_timing,
        "word_timing": "estimated",
        "sentences": out_sentences,
        "words": out_words,
    }


def wav_duration_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        return w.getnframes() / rate if rate else 0.0


def concat_wavs(parts: list[Path], out: Path) -> bool:
    """Concatenate WAV files with identical parameters into one. False on mismatch."""
    if not parts:
        return False
    params = None
    frames: list[bytes] = []
    for p in parts:
        with wave.open(str(p), "rb") as w:
            this = (w.getnchannels(), w.getsampwidth(), w.getframerate())
            if params is None:
                params = this
            elif this != params:
                return False
            frames.append(w.readframes(w.getnframes()))
    assert params is not None
    with wave.open(str(out), "wb") as w:
        w.setnchannels(params[0])
        w.setsampwidth(params[1])
        w.setframerate(params[2])
        for chunk in frames:
            w.writeframes(chunk)
    return True


def synthesize_with_marks(
    text: str,
    generate: Callable[[str, Path], bool],
    output_file: Path,
    *,
    playback_speed: float = 1.0,
) -> dict | None:
    """Synthesize text one sentence at a time and return marks in playback time.

    `generate(sentence, path)` is the daemon's own synthesis call. playback_speed
    is the afplay rate (1.0 when speed is baked into the audio by length_scale),
    used to convert WAV seconds into the seconds the listener actually hears.
    Returns None if any sentence fails or the parts cannot be joined; the caller
    then falls back to whole-text synthesis.
    """
    sentences = split_sentences(text)
    parts: list[Path] = []
    durations: list[float] = []
    factor = playback_speed if playback_speed > 0 else 1.0
    try:
        for i, sentence in enumerate(sentences):
            part = output_file.with_name(f"{output_file.stem}_part{i}.wav")
            if not generate(sentence, part) or not part.exists():
                return None
            parts.append(part)
            durations.append(wav_duration_seconds(part) / factor)
        if len(parts) == 1:
            parts[0].replace(output_file)
            parts = []
        elif not concat_wavs(parts, output_file):
            return None
        return build_marks(sentences, durations, text=text)
    finally:
        for p in parts:
            p.unlink(missing_ok=True)


def estimated_marks(text: str, wav_seconds: float, *, playback_speed: float = 1.0) -> dict:
    """Marks for a WAV synthesized in one piece: one sentence span, words estimated."""
    factor = playback_speed if playback_speed > 0 else 1.0
    return build_marks(
        [text.strip()], [wav_seconds / factor], text=text, sentence_timing="estimated"
    )


def to_playback_ms(wav_seconds: float, speed: float, speed_method: str) -> int:
    """Convert a position in WAV seconds to milliseconds of listening time."""
    factor = speed if (speed_method == "playback" and speed > 0) else 1.0
    return round(wav_seconds / factor * 1000)


# --- HTTP surface ---


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        token: str,
        allowed_origins: list[str],
        log_fn: Callable[[str], None],
        read_playback_state: Callable[[], dict],
        clear_current_message: Callable[[], None],
        set_paused: Callable[[bool], dict],
        mic_hold_max_s: Callable[[], float] | None = None,
        set_let_through: Callable[[list[str]], dict] | None = None,
        read_output_device: Callable[[], dict | None] | None = None,
        preempt: Callable[[], None] | None = None,
        room_voice: Callable[[str, bool | None], dict | None] | None = None,
        voice_marks: Callable[[], list] | None = None,
    ) -> None:
        super().__init__(address, BridgeHandler)
        self.voice_marks = voice_marks or config_voice_marks
        self.token = token
        self.allowed_origins = set(allowed_origins)
        self.log_fn = log_fn
        self.read_playback_state = read_playback_state
        self.clear_current_message = clear_current_message
        self.set_paused = set_paused
        self.mic_hold_max_s = mic_hold_max_s or (lambda: 0.0)
        self.set_let_through = set_let_through
        self.read_output_device = read_output_device or (lambda: None)
        self.preempt = preempt or (lambda: None)
        self.room_voice = room_voice


# Reads a page polls; a 200 from one is not logged (BridgeHandler.log_request).
_POLLED_READS = frozenset({"/pause", "/health", "/jobs", "/queue", "/voice"})


class BridgeHandler(BaseHTTPRequestHandler):
    # Narrowed for the reader: BridgeHTTPServer is the only server this handler is built by.
    server: BridgeHTTPServer  # ty: ignore[invalid-mutable-override]
    protocol_version = "HTTP/1.1"

    # -- plumbing --

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        self.server.log_fn(f"http {self.address_string()} {format % args}")

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Every request but a read a page polls that answered 200: those were 91% of the log.

        2026-10-23: 61,598 of 67,299 daemon.log lines were `GET /pause ... 200`, about two a
        second from a page, and they buried the lines that told the story of a lost reply.
        """
        ok = isinstance(code, int) and int(code) == 200
        if ok and self.command == "GET" and urlsplit(self.path).path in _POLLED_READS:
            return
        super().log_request(code, size)

    def _origin_allowed(self) -> str | None:
        origin = self.headers.get("Origin")
        if origin and origin in self.server.allowed_origins:
            return origin
        return None

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        origin = self._origin_allowed()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return secrets.compare_digest(header[len("Bearer ") :].strip(), self.server.token)

    def _gate(self) -> bool:
        """Origin and token checks shared by every non-preflight request."""
        origin = self.headers.get("Origin")
        if origin and not self._origin_allowed():
            self._send_json(403, {"error": "origin not allowed", "origin": origin})
            return False
        if not self._authorized():
            self._send_json(401, {"error": "missing or invalid bearer token"})
            return False
        return True

    def _read_body(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "body too large"})
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "body is not JSON"})
            return None
        if not isinstance(body, dict):
            self._send_json(400, {"error": "body must be a JSON object"})
            return None
        return body

    # -- verbs --

    def do_OPTIONS(self) -> None:  # noqa: N802
        origin = self._origin_allowed()
        if not origin:
            self._send_json(403, {"error": "origin not allowed"})
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if not self._gate():
            return
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(200, {"ok": True, "version": __version__})
        elif path == "/voices":
            config = load_raw_config()
            personas = {
                name: {"description": p.get("description", ""), "speed": p.get("speed", 2.0)}
                for name, p in config.get("personas", {}).items()
            }
            self._send_json(
                200, {"active": config.get("active_persona", "claude-prime"), "personas": personas}
            )
        elif path.startswith("/jobs/"):
            job = JOBS.get(path[len("/jobs/") :])
            if job is None:
                self._send_json(404, {"error": "unknown job"})
            else:
                job.pop("updated_at", None)
                self._send_json(200, job)
        elif path == "/jobs":
            query = parse_qs(self.path.partition("?")[2])
            source = (query.get("source") or [""])[0]
            if not source:
                self._send_json(400, {"error": "source is required: /jobs?source=<name>"})
                return
            jobs = JOBS.by_source(source)
            for job in jobs:
                job.pop("updated_at", None)
            self._send_json(200, {"source": source, "jobs": jobs})
        elif path == "/pause":
            self._send_json(
                200,
                pause_view(
                    self.server.read_playback_state(), self.server.mic_hold_max_s(), self.server.read_output_device(),
                    reel.read_status(), marks=self.server.voice_marks(),
                ),
            )
        elif path == "/queue":
            query = parse_qs(self.path.partition("?")[2])
            by = (query.get("by") or ["room"])[0]
            if by != "room":
                self._send_json(400, {"error": "by must be room: /queue?by=room"})
                return
            self._send_json(200, queue_by_room(msgqueue.scan(), self.server.read_playback_state()))
        elif path == "/voice":
            query = parse_qs(self.path.partition("?")[2])
            self._voice((query.get("room") or [""])[0], None)
        else:
            self._send_json(404, {"error": "no such route"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._gate():
            return
        path = self.path.split("?", 1)[0]
        body = self._read_body()
        if body is None:
            return
        if path == "/speak":
            self._speak(body)
        elif path == "/stop":
            self._stop(body)
        elif path == "/pause":
            self._pause(body)
        elif path == "/queue/drop":
            self._drop()
        elif path == "/voice":
            on = body.get("on")
            if not isinstance(on, bool):
                self._send_json(400, {"error": "on must be true or false"})
                return
            self._voice(str(body.get("room") or ""), on)
        else:
            self._send_json(404, {"error": "no such route"})

    def _speak(self, body: dict) -> None:
        text = str(body.get("text", "")).strip()
        if not text:
            self._send_json(400, {"error": "text is required"})
            return
        session = str(body.get("session") or "")
        if session and not SESSION_RE.fullmatch(session):
            self._send_json(400, {"error": "session must be owner--house--room in letters, digits, _ . -"})
            return
        room_voice = body.get("room_voice", False)
        if not isinstance(room_voice, bool):
            self._send_json(400, {"error": "room_voice must be true or false"})
            return
        if room_voice and body.get("persona"):
            self._send_json(400, {"error": "room_voice and persona are exclusive: send one"})
            return
        if room_voice and not session:
            self._send_json(400, {"error": "room_voice needs a session"})
            return
        config = load_raw_config()
        personas = config.get("personas", {})
        if room_voice:
            # The room's own voice or nothing: a client whose rule is "never substitute" asks
            # for this, and the active persona is a substitute (codex-tts, 2026-11-04).
            own = own_room_persona(config, session)
            if own is None:
                self._send_json(409, {"error": "this room has no voice of its own", "session": session})
                return
            persona = own
        else:
            persona = str(body.get("persona") or room_persona(config, session))
        if persona not in personas:
            self._send_json(400, {"error": "unknown persona", "persona": persona})
            return
        persona_config = personas[persona]
        max_chars = int(persona_config.get("max_chars", DEFAULT_MAX_CHARS))
        if len(text) > max_chars:
            self._send_json(413, {"error": "text too long", "max_chars": max_chars})
            return
        source = re.sub(r"[^A-Za-z0-9_.-]", "", str(body.get("source") or "browser"))[:32]
        label = str(body.get("label", ""))[:80]
        lane = str(body.get("lane") or "")
        if lane not in ("", msgqueue.BACKGROUND_LANE, msgqueue.NOW_LANE):
            self._send_json(400, {"error": "lane must be omitted, \"background\" or \"now\"", "lane": lane})
            return
        name = str(body.get("name") or "").strip()
        if len(name) > 64:
            self._send_json(400, {"error": "name is 64 characters at most"})
            return
        speed = body.get("speed")
        if speed is not None and (
            isinstance(speed, bool) or not isinstance(speed, (int, float)) or not SPEED_MIN <= speed <= SPEED_MAX
        ):
            self._send_json(400, {"error": f"speed is a number from {SPEED_MIN} to {SPEED_MAX}", "speed": speed})
            return
        msg = write_bridge_message(
            text,
            persona=persona,
            persona_config=persona_config,
            source=source or "browser",
            label=label,
            want_marks=bool(body.get("want_marks", False)),
            lane=lane,
            session=session,
            name=name,
            speed=None if speed is None else float(speed),
        )
        if lane == msgqueue.NOW_LANE and may_play(
            self.server.read_playback_state(), str(msg.get("session_id", "")), lane, msg.get("timestamp")
        ):
            # After the file is written: the loop's next scan must find what it was cut off for.
            self.server.preempt()
        self._send_json(202, {"id": msg["id"], "state": "queued"})

    def _stop(self, body: dict) -> None:
        source = str(body.get("source") or "browser")
        flushed = flush_source(source)
        stopped_current = False
        state = self.server.read_playback_state()
        current = state.get("current_message") or {}
        if current.get("source") == source and current.get("id"):
            if state.get("audio_pid"):
                # Playing right now: the play loop sees the cancel and kills the player.
                JOBS.request_cancel(current["id"])
            else:
                # Paused between plays: nothing to kill, just forget the replay.
                self.server.clear_current_message()
                JOBS.update(current["id"], state="cancelled")
            stopped_current = True
        preempted = state.get("preempted_message") or {}
        if preempted.get("source") == source and preempted.get("id"):
            # Cut off by a now block and waiting to resume: a stop means it does not.
            write_playback_state(preempted_message=None)
            JOBS.update(preempted["id"], state="cancelled")
            stopped_current = True
        self._send_json(200, {"flushed": flushed, "stopped_current": stopped_current})

    def _drop(self) -> None:
        """Drop every message queued, from rooms and pages alike; the hold stays as it is.

        The same drop-all control `claude-tts kraken --drop` writes: the daemon takes it at the
        top of its next pass, held or not, and writes one `dropped (kraken)` ledger outcome per
        hook message. The reply waits up to DROP_WAIT_S for that; `taken` false means the
        control is in the queue and the daemon has not acted on it yet.
        """
        ids = [str(m["id"]) for m in msgqueue.scan() if m.get("type") != "control" and m.get("id")]
        taken = True
        if ids:
            control = msgqueue.write_drop_all_message(ids)
            deadline = time.monotonic() + DROP_WAIT_S
            while control.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            taken = not control.exists()
        self.server.log_fn(f"Bridge asked to drop {len(ids)} queued message(s)")
        self._send_json(200, {"dropped": len(ids), "taken": taken})

    def _voice(self, room: str, on: bool | None) -> None:
        """A room's one voice switch (roomvoice.py): read it (on None) or turn it on or off.

        The same switch `claude-tts voice` and `claude-tts mute|unmute --room` flip: on unmutes
        the room and lets it through a person's hold; off mutes it and takes it off the list.
        The reply is the room's voice read back afterwards, never a copy the page keeps.
        """
        if self.server.room_voice is None:
            self._send_json(501, {"error": "this daemon has no room voice switch"})
            return
        if not _ROOM_KEY.match(room):
            self._send_json(400, {"error": "room is required: a room tag or session id"})
            return
        view = self.server.room_voice(room, on)
        if view is None:
            self._send_json(404, {"error": "no session here belongs to this room", "room": room})
            return
        if on is not None:
            self.server.log_fn(f"Bridge turned room {room} {'on' if on else 'off'}")
        self._send_json(200, view)

    def _pause(self, body: dict) -> None:
        """Hold or release the whole queue. No "paused" in the body toggles.

        `let` (a list of room tags or session ids) holds everyone and lets those rooms play;
        it replaces the list. `{"paused": false}` releases everyone, list included. Under a
        person's hold, while a click plays through it, a toggle or `{"paused": true}` stops
        that read and the hold stays, as the hotkey does (`stopped_read` in the reply).
        """
        before = self.server.read_playback_state()
        want = body.get("paused")
        let = body.get("let")
        read = click_read_through_hold(before)
        if read and let is None and (want is None or want is True):
            stop_read(read)
            self.server.log_fn("Bridge stopped the read playing through the hold; the hold stays")
            view = self._view(before)
            view["changed"] = False
            view["stopped_read"] = read
            self._send_json(200, view)
            return
        if want is None and let is None:
            want = not before.get("paused", False)
        elif want is not None and not isinstance(want, bool):
            self._send_json(400, {"error": "paused must be true or false"})
            return
        if let is not None:
            if want is False:
                self._send_json(400, {"error": "let needs the hold; release with paused false alone"})
                return
            if self.server.set_let_through is None:
                self._send_json(501, {"error": "this daemon has no selective hold"})
                return
            if not isinstance(let, list) or len(let) > 32 or not all(
                isinstance(r, str) and _ROOM_KEY.match(r) for r in let
            ):
                self._send_json(400, {"error": "let must be a list of up to 32 room tags or session ids"})
                return
            rev = body.get("let_rev")
            if rev is not None and not isinstance(rev, str):
                self._send_json(400, {"error": "let_rev must be the string GET /pause gave"})
                return
            try:
                with voice_lock():
                    status, view = self._pause_let(list(dict.fromkeys(let)), rev)
            except TimeoutError as e:
                self._send_json(503, {"error": f"the voice lock is busy, nothing written: {e}"})
                return
            self._send_json(status, view)
            return
        else:
            changed = bool(before.get("paused", False)) != want
            if changed:
                after = self.server.set_paused(bool(want))
                self.server.log_fn(f"Bridge {'paused' if want else 'resumed'} the queue")
            else:
                after = before
        view = self._view(after)
        view["changed"] = changed
        self._send_json(200, view)

    def _view(self, state: dict) -> dict:
        return pause_view(state, self.server.mic_hold_max_s(), marks=self.server.voice_marks())

    def _pause_let(self, rooms: list[str], rev: str | None) -> tuple[int, dict]:
        """Write a let list, with the voice lock held: compare, write, turn voices on, one step.

        Every mute takes the same lock (config.voice_lock), so none lands between the compare
        and the write. With the let_rev the page read, a list that moved since (any mute, any
        list write) is 409 and nothing is written; a muted room named is then turned on, since
        the person saw it muted and chose it. With no let_rev nothing can be turned on: a muted
        room named is left off the list, held and muted, and the reply names it in
        `left_muted` (codex-tts, 12-05: an old list must not be a reactivation command).
        """
        assert self.server.set_let_through is not None
        before = self.server.read_playback_state()
        if rev is not None and rev != let_rev(before, self.server.voice_marks()):
            # The list or a mute moved since the page read it (a mute, another page, the CLI):
            # nothing is written, and the reply is the list as it is now, to read again.
            view = self._view(before)
            view["changed"] = False
            view["error"] = "the let-through list or a mute changed since let_rev was read; read it again"
            self.server.log_fn("Bridge refused a let list sent with a stale let_rev; nothing changed")
            return 409, view
        left_muted: list[str] = []
        if rev is None:
            left_muted = self._muted(rooms)
            rooms = [r for r in rooms if r not in left_muted]
        after = self.server.set_let_through(rooms)
        changed = (bool(before.get("paused")), list(before.get("let_through") or [])) != (
            True,
            list(after.get("let_through") or []),
        )
        if changed:
            self.server.log_fn(f"Bridge held the queue, letting {', '.join(rooms) or 'nobody'} through")
        if left_muted:
            self.server.log_fn(
                f"Bridge left {', '.join(left_muted)} muted and off the list: a let with no let_rev turns no voice on"
            )
        # A room let through is heard: its voice switch goes on too (roomvoice.py, 9.98.0; JMO
        # 12-02, hear's box and `claude-tts mute` are one bit), only under a current let_rev.
        voice_on = self._voice_on(rooms) if rev is not None else []
        if voice_on:
            changed = True
            self.server.log_fn(f"Bridge turned on the voice of {', '.join(voice_on)}: let through, it was muted")
            after = self.server.read_playback_state()
        view = self._view(after)
        view["changed"] = changed
        view["voice_on"] = voice_on
        view["left_muted"] = left_muted
        return 200, view

    def _muted(self, rooms: list[str]) -> list[str]:
        """The rooms named whose voice switch is off; a name with no switch is not one."""
        if self.server.room_voice is None:
            return []
        out = []
        for room in rooms:
            view = self.server.room_voice(room, None)
            if view is not None and not view["on"]:
                out.append(room)
        return out

    def _voice_on(self, rooms: list[str]) -> list[str]:
        """Turn on the voice of each room in a let list whose voice is off, through the room voice switch."""
        if self.server.room_voice is None:
            return []
        turned = []
        for room in rooms:
            view = self.server.room_voice(room, None)
            if view is not None and not view["on"]:
                self.server.room_voice(room, True)
                turned.append(room)
        return turned


def pause_view(
    state: dict,
    mic_hold_max_s: float = 0.0,
    output_device: dict | None = None,
    reel_status: dict | None = None,
    *,
    marks: list | None = None,
) -> dict:
    """The hold as a page sees it: the flag, who set it and since when, whether audio is out.

    `held_until` is the moment the daemon lets a mic hold go on its own (the hold's
    start plus mic_pause_max_s) so a page can grey its Resume button while a
    recording holds the floor and show how long that can last; a person's hold has
    no bound, so it is null there. Both times are RFC 3339 in UTC, null when not held.
    `held_for_s` is the hold's age. `unheard`, `hold_cost` and `reel_ready` are what a
    person's hold has kept from them so far (reel.py's status, only while it is the same
    hold): the replies not played, what was dropped by name (trimmed, stale, expired,
    dropped), and whether a TLDL reel is due; `reel_last_at` is when the last one was made.
    `meeting` is the call holding every voice beside any pause (meeting.py): the apps with
    the microphone and since when, null when there is none; a Resume does not end it.
    `paused_from` is who wrote a person's pause, in words ("claude-tts pause, pid 42 under
    bash < claude, on mac, at 19:52:07Z"), null for any other hold or a writer that named nothing.
    """
    current = state.get("current_message") or {}
    meeting = state.get("meeting")
    meeting_view = None
    if in_meeting(state) and isinstance(meeting, dict):
        began = meeting.get("since")
        meeting_view = {
            "apps": [str(a) for a in meeting["apps"]],
            "since": _rfc3339(float(began)) if isinstance(began, (int, float)) and not isinstance(began, bool) else None,
        }
    paused = bool(state.get("paused", False))
    since = state.get("paused_since") if paused else None
    if not isinstance(since, (int, float)) or isinstance(since, bool):
        since = None
    held_until = None
    if since is not None and state.get("paused_by") == "mic" and mic_hold_max_s > 0:
        held_until = _rfc3339(since + mic_hold_max_s)
    rs = reel_status or {}
    same_hold = since is not None and isinstance(rs.get("held_since"), (int, float)) and abs(rs["held_since"] - since) < 1
    last = rs.get("reel_last_at") if same_hold else None
    return {
        "paused": paused,
        "paused_by": state.get("paused_by") if paused else None,
        "held_since": _rfc3339(since) if since is not None else None,
        "held_until": held_until,
        "let_through": [str(r) for r in (state.get("let_through") or [])] if paused else [],
        "mic_held": bool(state.get("mic_held")) if paused else False,
        "speaking": bool(state.get("audio_pid")),
        "current": {k: current[k] for k in ("id", "source", "project") if current.get(k)},
        "output_device": _output_device_view(output_device),
        "held_for_s": round(time.time() - since) if since is not None else None,
        "unheard": int(rs.get("unheard") or 0) if same_hold else 0,
        "hold_cost": dict(rs.get("hold_cost") or {}) if same_hold else {},
        "reel_ready": bool(rs.get("reel_ready")) if same_hold else False,
        "reel_last_at": _rfc3339(float(last)) if isinstance(last, (int, float)) else None,
        "meeting": meeting_view,
        "paused_from": (describe_pause_source(state.get("paused_from")) or None)
        if paused and state.get("paused_by") == "user"
        else None,
        "let_rev": let_rev(state, marks or []),
    }


def let_rev(state: dict, marks: list | None = None) -> str:
    """The revision a page read: the person's hold, the rooms on its list, and every session's mute.

    marks is config.voice_marks(): each session's mute as written and the global default. A POST
    /pause that sends `let` with the `let_rev` it read is refused (409) when any of these moved
    since, so a page holding a stale view cannot turn on the voice of a room muted after it read
    (codex-tts, 12-04 and 12-05: an old list must not be a reactivation command). Order does not
    count.
    """
    person = bool(state.get("paused")) and state.get("paused_by") == "user"
    since = state.get("paused_since") if person else None
    rooms = sorted(str(r) for r in (state.get("let_through") or [])) if person else []
    hold_key = since if isinstance(since, (int, float)) and not isinstance(since, bool) else None
    key = json.dumps([hold_key, rooms, sorted(marks or [], key=lambda m: str(m[0]))])
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _output_device_view(device: object) -> dict | None:
    """The Mac's default output as the daemon last saw it: name, transport, checked_at in RFC 3339."""
    if not isinstance(device, dict) or not device.get("name"):
        return None
    checked = device.get("checked_at")
    return {
        "name": str(device["name"]),
        "transport": str(device.get("transport") or ""),
        "checked_at": _rfc3339(float(checked)) if isinstance(checked, (int, float)) and not isinstance(checked, bool) else None,
    }


def queue_by_room(messages: list[dict], state: dict, now: float | None = None) -> dict:
    """How far behind each friend is: queued messages per room, the oldest's age, and whether
    the room is held right now.

    A room is the tag of the message's session id (see state.room_tag); a page's messages
    are grouped under their `source`. Control messages are not speech and are not counted.
    Rooms come oldest-first, so the one JMO is furthest behind on is first. `held` is the
    hold as it applies to that room this instant (state.may_play), so a page can show which
    toggles are open; `oldest_queued_at` is RFC 3339 UTC and `oldest_age_s` wall-clock
    seconds, hold time included, which is what "how far behind am I" means.
    """
    t = time.time() if now is None else now
    rooms: dict[str, dict] = {}
    for m in messages:
        if m.get("type") == "control":
            continue
        session = str(m.get("session_id") or "")
        key = str(m.get("source") or room_tag(session) or "unknown")
        ts = m.get("timestamp")
        ts_f = float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else t
        row = rooms.setdefault(key, {"room": key, "queued": 0, "oldest": ts_f, "session": session})
        row["queued"] += 1
        row["oldest"] = min(row["oldest"], ts_f)
    out: list[dict[str, Any]] = []
    for row in sorted(rooms.values(), key=lambda r: r["oldest"]):
        out.append(
            {
                "room": row["room"],
                "queued": row["queued"],
                "oldest_queued_at": _rfc3339(row["oldest"]),
                "oldest_age_s": max(0, int(t - row["oldest"])),
                "held": not may_play(state, row["session"]),
            }
        )
    return {
        "by": "room",
        "paused": bool(state.get("paused", False)),
        "total": sum(int(r["queued"]) for r in out),
        "rooms": out,
    }


# A room tag (tts, notes) or a session id (alice--claude--claude-code-tts).
_ROOM_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _rfc3339(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# --- Lifecycle ---


class Bridge:
    """Owns the listener thread. start() returns False if the port is taken."""

    def __init__(
        self,
        *,
        log_fn: Callable[[str], None],
        read_playback_state: Callable[[], dict],
        clear_current_message: Callable[[], None],
        set_paused: Callable[[bool], dict],
        mic_hold_max_s: Callable[[], float] | None = None,
        set_let_through: Callable[[list[str]], dict] | None = None,
        read_output_device: Callable[[], dict | None] | None = None,
        preempt: Callable[[], None] | None = None,
        room_voice: Callable[[str, bool | None], dict | None] | None = None,
        voice_marks: Callable[[], list] | None = None,
    ) -> None:
        self._log = log_fn
        self._read_state = read_playback_state
        self._clear_current = clear_current_message
        self._set_paused = set_paused
        self._mic_hold_max_s = mic_hold_max_s or (lambda: 0.0)
        self._set_let_through = set_let_through
        self._read_output_device = read_output_device
        self._preempt = preempt
        self._room_voice = room_voice
        self._voice_marks = voice_marks
        self._server: BridgeHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int | None:
        return self._server.server_address[1] if self._server else None

    def start(self, http_config: dict | None = None) -> bool:
        cfg = http_config or get_http_config()
        bind = str(cfg.get("bind", DEFAULT_BIND))
        port = int(cfg.get("port", DEFAULT_PORT))
        token = ensure_token()
        try:
            self._server = BridgeHTTPServer(
                (bind, port),
                token=token,
                allowed_origins=[str(o) for o in cfg.get("allowed_origins", [])],
                log_fn=self._log,
                read_playback_state=self._read_state,
                clear_current_message=self._clear_current,
                set_paused=self._set_paused,
                mic_hold_max_s=self._mic_hold_max_s,
                set_let_through=self._set_let_through,
                read_output_device=self._read_output_device,
                preempt=self._preempt,
                room_voice=self._room_voice,
                voice_marks=self._voice_marks,
            )
        except OSError as e:
            self._log(f"HTTP bridge could not listen on {bind}:{port}: {e}")
            self._server = None
            return False
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="tts-http-bridge", daemon=True
        )
        self._thread.start()
        self._log(f"HTTP bridge listening on {bind}:{self.port} (token in {TOKEN_FILE})")
        return True

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None
