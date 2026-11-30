"""The sound a summon plays before its words: a soft chime or a low hum, made here, no file shipped.

JMO, 2026-11-29, after a summon test played on the old Mac: "I heard it ... It would be better to
be a peaceful kind of chime or humm or something." So a summon opens with a sound and then says
its words, which still name the room and what it needs. The sound is written as a WAV by the
standard library alone (wave, math), the same on every machine, with nothing to install.

The machine that plays the summon chooses the sound: config key `summon_sound` ("chime", "hum"
or "none"). One summon can ask for another with `claude-tts summon --sound NAME`, which the
message carries as `summon_sound`. With neither, it is DEFAULT. The default lives here and not
in DEFAULT_CONFIG, so a later change reaches every install, as meeting_hold's does.
"""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

SOUNDS = ("chime", "hum", "none")
DEFAULT = "chime"
RATE = 22050
PEAK = 0.4  # of full scale: a summon's volume comes from the raise, not from a loud sample


def choose(asked: object, configured: object) -> tuple[str, str]:
    """The sound to play, and a note for the log when a name was not one of SOUNDS.

    The message's own ask wins over the config, and the config over DEFAULT. A name that is not
    a sound is passed over with a note naming it, so a typo plays the next choice, not silence.
    """
    notes: list[str] = []
    for where, value in (("message", asked), ("config summon_sound", configured)):
        if value is None or value == "":
            continue
        name = str(value).strip().lower()
        if name in SOUNDS:
            return name, "; ".join(notes)
        notes.append(f"{where} names {value!r}, not one of {', '.join(SOUNDS)}")
    return DEFAULT, "; ".join(notes)


def _chime(t: float) -> float:
    """Two soft bell notes a fifth apart, falling: C5, then F4 from 0.45 s, each dying away."""
    out = 0.0
    for start, freq in ((0.0, 523.25), (0.45, 349.23)):
        u = t - start
        if u < 0:
            continue
        attack = min(1.0, u / 0.012)
        decay = math.exp(-u / 0.55)
        tone = math.sin(2 * math.pi * freq * u) + 0.25 * math.sin(2 * math.pi * 2 * freq * u)
        out += attack * decay * tone
    return out


def _hum(t: float, length: float) -> float:
    """A low G with its fifth, swelling in and out, with a slow breath of tremolo."""
    rise, fall = 0.8, 1.0
    if t < rise:
        env = math.sin(0.5 * math.pi * t / rise) ** 2
    elif t > length - fall:
        env = math.sin(0.5 * math.pi * max(0.0, length - t) / fall) ** 2
    else:
        env = 1.0
    tremolo = 1.0 - 0.12 * (0.5 - 0.5 * math.cos(2 * math.pi * 3.0 * t))
    tone = (
        math.sin(2 * math.pi * 196.0 * t)
        + 0.5 * math.sin(2 * math.pi * 293.66 * t)
        + 0.15 * math.sin(2 * math.pi * 392.0 * t)
    )
    return env * tremolo * tone


LENGTHS = {"chime": 2.0, "hum": 2.6}


def samples(name: str) -> list[float]:
    """The sound as floats in [-PEAK, PEAK]; empty for "none" or a name that is not a sound."""
    length = LENGTHS.get(name)
    if length is None:
        return []
    n = int(RATE * length)
    raw = [_chime(i / RATE) if name == "chime" else _hum(i / RATE, length) for i in range(n)]
    top = max(abs(x) for x in raw) or 1.0
    # The last 20 ms go to zero, so the player never ends on a click.
    tail = int(RATE * 0.02)
    return [PEAK * x / top * min(1.0, (n - 1 - i) / tail) for i, x in enumerate(raw)]


def write_wav(name: str, path: Path) -> bool:
    """Write the sound as 16-bit mono WAV at path; False, and nothing written, when it is silent."""
    data = samples(name)
    if not data:
        return False
    frames = b"".join(struct.pack("<h", round(x * 32767)) for x in data)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(frames)
    return True
