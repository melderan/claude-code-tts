"""Render: a room's words as an audio file, made by the daemon and never played.

`claude-tts render --from-file PATH --id ID` writes one job into ``~/.claude-tts/render/queue/``.
The daemon on the Mac takes it between messages, speaks the text in the room's persona into a
WAV, converts it to AAC with afconvert (64 kbit/s mono, in an .m4a) and writes the result to
``~/.claude-tts/render/<room>/<id>.m4a``, with ``<id>.json`` beside it saying what it is. Where
afconvert is missing the WAV is kept as ``<id>.wav``. A render makes no sound, so nothing that
holds a voice holds it: a person's hold, a pause, a call, a recording or the room's mute.

The jobs are their own directory, not the play queue, so a new prompt's supersede, the queue's
age and depth trims and the hold never touch them. This module is the only one that names it.

The clips are bounded from the first one (primal-coin-no-unbounded-storage-growth): at every
render the daemon deletes clips older than config ``render_keep_hours`` (24), then the oldest
until the rest are under ``render_max_mb`` (200), and logs what went. A caller that has used its
clip deletes it at once with ``claude-tts render --done ID``.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

DEFAULT_KEEP_HOURS = 24.0
DEFAULT_MAX_MB = 200.0
AAC_BITRATE = 64000
CLIP_SUFFIXES = (".m4a", ".wav")
QUEUE = "queue"
OUTCOME_RENDERED = "rendered"

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def render_dir() -> Path:
    """The render root; read at call time so HOME decides."""
    return Path.home() / ".claude-tts" / "render"


def queue_dir() -> Path:
    return render_dir() / QUEUE


def valid_id(render_id: str) -> bool:
    """An id is a file name and nothing else: letters, digits, dot, dash, underscore, 1-128, no leading dot."""
    return bool(_ID.fullmatch(render_id)) and ".." not in render_id


def room_dir_name(session_id: str) -> str:
    """A session id as one directory name; never the queue's."""
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in session_id).strip(".")
    return "room-queue" if safe == QUEUE else safe or "unknown"


def room_dir(session_id: str) -> Path:
    return render_dir() / room_dir_name(session_id)


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def write_job(job: dict) -> Path:
    """One job file in the queue, written whole or not at all; the name sorts oldest first."""
    name = f"{time.time():.6f}-{job['id']}.json"
    path = queue_dir() / name
    _write_json_atomic(path, job)
    return path


def pending_jobs() -> list[Path]:
    """The job files waiting, oldest first; a temp file being written is not one."""
    try:
        return sorted(p for p in queue_dir().glob("*.json") if not p.name.startswith("."))
    except OSError:
        return []


def read_job(path: Path) -> dict | None:
    """The job in path, or None when it is torn, not an object, or names an id that is not a file name."""
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(job, dict) or not valid_id(str(job.get("id") or "")):
        return None
    if not isinstance(job.get("text"), str) or not isinstance(job.get("session_id"), str):
        return None
    return job


def clip_paths(session_id: str, render_id: str) -> list[Path]:
    """Every file a render of this id may have left: the clip in either format and its card."""
    base = room_dir(session_id)
    return [base / f"{render_id}{s}" for s in (*CLIP_SUFFIXES, ".json")]


def done(session_id: str, render_id: str) -> list[Path]:
    """Delete a used clip and its card; the paths that were there."""
    gone = []
    for p in clip_paths(session_id, render_id):
        try:
            p.unlink()
            gone.append(p)
        except FileNotFoundError:
            continue
    return gone


def convert(wav: Path, out_base: Path, run: Callable[..., object] = subprocess.run) -> Path | None:
    """The WAV as out_base.m4a (AAC, mono, 64 kbit/s) through afconvert, else out_base.wav.

    Written beside the target under a temp name and moved into place, so a reader never sees half
    a clip. None when neither could be written.
    """
    out_base.parent.mkdir(parents=True, exist_ok=True)
    tag = secrets.token_hex(4)
    afconvert = shutil.which("afconvert")
    if afconvert:
        target = out_base.with_suffix(".m4a")
        tmp = target.with_name(f".{target.stem}.{tag}.m4a")
        try:
            run(
                [afconvert, "-f", "m4af", "-d", "aac", "-b", str(AAC_BITRATE), "-c", "1", str(wav), str(tmp)],
                check=True, capture_output=True, timeout=120,
            )
            if tmp.exists() and tmp.stat().st_size > 0:
                os.replace(tmp, target)
                out_base.with_suffix(".wav").unlink(missing_ok=True)
                return target
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            tmp.unlink(missing_ok=True)
    target = out_base.with_suffix(".wav")
    tmp = target.with_name(f".{target.stem}.{tag}.wav")
    try:
        shutil.copyfile(wav, tmp)
        os.replace(tmp, target)
        out_base.with_suffix(".m4a").unlink(missing_ok=True)
        return target
    except OSError:
        return None
    finally:
        tmp.unlink(missing_ok=True)


def write_card(clip: Path, card: dict) -> None:
    _write_json_atomic(clip.with_suffix(".json"), card)


@dataclass
class Pruned:
    aged: int = 0
    over_cap: int = 0
    bytes_freed: int = 0


def prune(keep_hours: float, max_mb: float, *, now: float | None = None, keep: Path | None = None) -> Pruned:
    """Bound the clips: older than keep_hours first, then the oldest until under max_mb.

    keep (the clip just made) is never removed for the cap, so a cap smaller than one clip still
    hands the caller its file. A clip's card goes with it; a card with no clip is removed too.
    Temp files older than an hour are swept (a daemon killed mid-convert).
    """
    now = time.time() if now is None else now
    out = Pruned()
    clips: list[tuple[float, int, Path]] = []
    root = render_dir()
    try:
        rooms = [d for d in root.iterdir() if d.is_dir() and d.name != QUEUE]
    except OSError:
        return out
    for d in rooms:
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for p in entries:
            try:
                st = p.stat()
            except OSError:
                continue
            if p.name.startswith("."):
                if now - st.st_mtime > 3600:
                    p.unlink(missing_ok=True)
                continue
            if p.suffix in CLIP_SUFFIXES:
                clips.append((st.st_mtime, st.st_size, p))
            elif p.suffix == ".json" and not any(p.with_suffix(s).exists() for s in CLIP_SUFFIXES):
                if now - st.st_mtime > 60:  # a card is written after its clip; give a racing writer a minute
                    p.unlink(missing_ok=True)

    def remove(p: Path, size: int) -> None:
        try:
            p.unlink()
        except FileNotFoundError:
            return
        p.with_suffix(".json").unlink(missing_ok=True)
        out.bytes_freed += size

    kept: list[tuple[float, int, Path]] = []
    for mtime, size, p in clips:
        if now - mtime > keep_hours * 3600 and p != keep:
            remove(p, size)
            out.aged += 1
        else:
            kept.append((mtime, size, p))
    total = sum(size for _, size, _ in kept)
    cap = max_mb * 1024 * 1024
    for _mtime, size, p in sorted(kept):
        if total <= cap:
            break
        if p == keep:
            continue
        remove(p, size)
        total -= size
        out.over_cap += 1
    return out


def limits(raw_config: dict) -> tuple[float, float]:
    """render_keep_hours and render_max_mb from config, the defaults for anything not a positive number."""

    def pos(key: str, default: float) -> float:
        v = raw_config.get(key)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else default

    return pos("render_keep_hours", DEFAULT_KEEP_HOURS), pos("render_max_mb", DEFAULT_MAX_MB)
