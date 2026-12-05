"""Claude Code TTS - Unified CLI entry point.

Usage: claude-tts <command> [args]

Replaces all individual bash scripts with a single Python CLI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_code_tts import __version__, spoken, summonsound
from claude_code_tts.config import (
    DEFAULT_VOICE,
    SHERPA_MODELS_DIR,
    TTS_CONFIG_FILE,
    TTS_SESSIONS_DIR,
    VOICES_DIR,
    TTSConfig,
    atomic_write_json,
    debug,
    load_config,
    load_raw_config,
    save_raw_config,
    session_del,
    session_file,
    session_read,
    session_set,
    set_session_muted,
)
from claude_code_tts.config import hf_cache_dir as _hf_cache_dir
from claude_code_tts.config import hf_model_cached as _hf_model_cached
from claude_code_tts.session import get_session_id

# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace) -> None:
    """Show TTS status for current session."""
    sid = get_session_id()
    cfg = load_config(sid)

    # Determine mute source: the session's own flag in mutes.d (9.100.0), else the old key
    from claude_code_tts import mutes

    if mutes.session_flag(sid) is not None:
        mute_source = "session"
    elif cfg.global_muted:
        mute_source = "global"
    elif cfg.default_muted:
        mute_source = "default_muted"
    else:
        mute_source = "default"

    # Daemon status, heartbeat age, queue depth
    from claude_code_tts.msgqueue import depth
    from claude_code_tts.state import HEARTBEAT_FILE, is_daemon_running, read_playback_state
    running, pid = is_daemon_running()
    daemon_status = f"running (PID {pid})" if running else "not running"
    heartbeat = "none"
    try:
        heartbeat = f"{time.time() - float(HEARTBEAT_FILE.read_text().strip()):.0f}s ago"
    except (OSError, ValueError):
        pass
    queued = depth()

    # Playback state
    pb = read_playback_state()
    pause_state = str(pb.get("paused", False)).lower()
    paused_by = pb.get("paused_by", "") or ""
    audio_pid = str(pb.get("audio_pid", ""))

    # Mic-aware pause
    raw_config = cfg.raw_config
    mic_aware = raw_config.get("mic_aware_pause", False)

    print(f"Session:  {sid}")
    print(f"Muted:    {str(cfg.muted).lower()} ({mute_source})")
    if skewed := mutes.skew(sid):
        print(f"Skew:     {skewed}")
    from claude_code_tts.roomvoice import describe as describe_voice
    from claude_code_tts.roomvoice import room_of, room_voice

    voice = room_voice(room_of(sid), daemon_up=running)
    if voice is not None:
        # The room's one switch read back, the words `claude-tts voice` and the bridge's /voice give.
        print(f"Voice:    {describe_voice(voice)}")
    from claude_code_tts.meeting import describe as describe_meeting
    from claude_code_tts.state import describe_pause_source, lets_through

    meeting = describe_meeting(pb.get("meeting"))
    let = [str(r) for r in (pb.get("let_through") or [])] if pause_state == "true" else []
    pause_detail = pause_state
    if paused_by == "user" and let and not pb.get("mic_held") and not meeting and lets_through(sid, let):
        # A focus hold that lets this room speak is not a pause for this room (Haley, 2026-10-28:
        # "Paused: true" while JMO heard the jmo room speak was a false line).
        pause_detail = "false (a hold lets this room through)"
    elif pause_state == "true" and paused_by:
        recording = ", recording" if pb.get("mic_held") else ""
        held = "; a hold, this room is not let through" if let and not recording else ""
        pause_detail = f"true (by {paused_by}{recording}{held})"
    print(f"Paused:   {pause_detail}")
    source = describe_pause_source(pb.get("paused_from")) if pause_state == "true" and paused_by == "user" else ""
    if source:
        print(f"Set by:   {source}")
    if meeting:
        print(f"Meeting:  {meeting}; every voice waits for it")
    if let:
        print(f"Letting through: {', '.join(let)}")
    if audio_pid and audio_pid != "None":
        try:
            os.kill(int(audio_pid), 0)
            print(f"Playing:  yes (PID {audio_pid})")
        except (ValueError, OSError):
            pass
    print(f"Persona:  {cfg.active_persona}")
    print(f"Mode:     {cfg.mode}")
    print(f"Daemon:   {daemon_status}")
    print(f"Heartbeat: {heartbeat}")
    print(f"Queue:    {queued} waiting")
    print(f"Mic-aware: {'enabled' if mic_aware else 'disabled'}")
    from claude_code_tts.state import read_output_device

    device = read_output_device()
    if device:
        from claude_code_tts.outputdevice import describe

        print(f"Output:   {describe(device)}")
    from claude_code_tts.reel import describe_hold, read_status
    from claude_code_tts.state import read_playback_state

    status, since = read_status(), read_playback_state().get("paused_since")
    same_hold = isinstance(since, (int, float)) and abs(float(status.get("held_since") or 0) - since) < 1
    hold = describe_hold(status) if same_hold else ""
    if hold and let:
        hold = f"only {', '.join(let)} {'speaks' if len(let) == 1 else 'speak'}; {hold}"
    if hold:
        print(f"Hold:     {hold}")


def cmd_meeting(args: argparse.Namespace) -> None:
    """What the meeting watch would see: one line per poll, against config's meeting_ignore.

    Reads Core Audio only, holds nothing and writes nothing, so it runs the same whether
    meeting_hold is on or off. Exit 1 when a poll could not see the microphone.
    """
    from claude_code_tts.meeting import DEFAULT_IGNORE, probe_lines

    raw = load_raw_config()
    ignore = raw.get("meeting_ignore", list(DEFAULT_IGNORE))
    print(f"Meeting hold: {'on' if raw.get('meeting_hold', False) else 'off'}; ignoring {', '.join(map(str, ignore)) or 'nothing'}")
    sys.exit(probe_lines(args.seconds, args.every, [str(a) for a in ignore]))


def _flatten_config(data: dict, prefix: str = "") -> dict[str, object]:
    """Dotted paths for every leaf; personas and project_personas stay whole (they are user data)."""
    out: dict[str, object] = {}
    for key, value in data.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict) and key not in ("personas", "project_personas"):
            out.update(_flatten_config(value, path + "."))
        else:
            out[path] = value
    return out


def _fmt_config_value(value: object) -> str:
    if isinstance(value, dict):
        return f"<{len(value)} entries>"
    return json.dumps(value)


def config_rows(stored: dict, defaults: dict) -> list[dict[str, str]]:
    """One row per key in either the stored config or the shipped default, with how they relate.

    note is "" when both hold the same value, CHANGED when they differ, "stored only" when the shipped
    default has no such key, and "not stored" when the file lacks it (the code's own fallback applies).
    """
    flat_stored = _flatten_config(stored)
    flat_default = _flatten_config(defaults)
    rows = []
    for key in sorted(set(flat_stored) | set(flat_default)):
        in_stored, in_default = key in flat_stored, key in flat_default
        if in_stored and in_default:
            note = "" if flat_stored[key] == flat_default[key] else "CHANGED"
        elif in_stored:
            note = "stored only, no shipped default"
        else:
            note = "not stored, code fallback applies"
        rows.append({
            "key": key,
            "stored": _fmt_config_value(flat_stored[key]) if in_stored else "-",
            "default": _fmt_config_value(flat_default[key]) if in_default else "-",
            "note": note,
        })
    return rows


def cmd_config(args: argparse.Namespace) -> None:
    """Show every stored config key next to the shipped default, so a stale value has nowhere to hide.

    JMO, 2026-09-30, after every rebuilt room started silent from a default_muted the file had kept
    since before 9.23.0: "We should have tooling that can detect stored vs defaults that we can ask."
    """
    from claude_code_tts.install import DEFAULT_CONFIG

    stored = load_raw_config()
    rows = config_rows(stored, DEFAULT_CONFIG)
    if getattr(args, "changed", False):
        rows = [r for r in rows if r["note"]]

    if getattr(args, "json", False):
        print(json.dumps({"file": str(TTS_CONFIG_FILE), "rows": rows}, indent=2))
        return

    print(f"Stored:  {TTS_CONFIG_FILE}" + ("" if stored else "  (missing or unreadable)"))
    print("Default: what claude-tts-install writes for a fresh install")
    print()
    if not rows:
        print("Every stored key matches the shipped default.")
        return
    width = max(len(r["key"]) for r in rows)
    swidth = max(len(r["stored"]) for r in rows)
    dwidth = max(len(r["default"]) for r in rows)
    print(f"{'KEY':<{width}}  {'STORED':<{swidth}}  {'DEFAULT':<{dwidth}}  NOTE")
    for r in rows:
        print(f"{r['key']:<{width}}  {r['stored']:<{swidth}}  {r['default']:<{dwidth}}  {r['note']}".rstrip())
    changed = sum(1 for r in rows if r["note"] == "CHANGED")
    print()
    print(f"{len(rows)} keys shown, {changed} differ from the shipped default. "
          "claude-tts config --changed hides the ones that match.")


def _no_such_room(room: str) -> None:
    print(f"No session in {TTS_SESSIONS_DIR} belongs to room {room!r}; nothing changed")
    print("Rooms are named as `claude-tts hold --let` names them: tts, or alice--claude--claude-code-tts")
    sys.exit(1)


def _voice_not_applied(outcome: dict) -> None:
    """A mute the authority did not apply (mutes.py): say why on stderr and exit 1.

    Away from the daemon's machine a mute is queued for the daemon; one it has not applied by
    the wait's end stays queued and is applied before anything plays when the daemon next runs.
    """
    reason = outcome.get("reason") or "not applied"
    print(f"Not applied: {reason}", file=sys.stderr)
    if outcome.get("queued"):
        print(f"Queued as voice op {outcome.get('id')}; the daemon applies it before anything plays.", file=sys.stderr)
    sys.exit(1)


def _set_room_muted(room: str, muted: bool) -> None:
    """Mute or unmute one room: the room's one switch (roomvoice.py), as `claude-tts voice off|on`.

    Prints each session, then whether the room is heard; exit 1 when no session is the room's.
    """
    from claude_code_tts.roomvoice import NotApplied, describe, set_room_voice
    from claude_code_tts.state import pause_source

    try:
        view = set_room_voice(
            room, not muted, source=pause_source(f"claude-tts {'mute' if muted else 'unmute'} --room {room}")
        )
    except NotApplied as e:
        _voice_not_applied(e.outcome)
        return
    if view is None:
        _no_such_room(room)
        return
    for s in view["sessions"]:
        print(f"{'Muted' if muted else 'Unmuted'}: {s['session']}")
    print(f"{len(view['sessions'])} session(s) of room {room} {'muted' if muted else 'unmuted'}")
    print(describe(view))


def cmd_voice(args: argparse.Namespace) -> None:
    """A room's one voice switch: show it, or turn it on or off (`mute --room` and the bridge's /voice are the same switch).

    Exit 0 when shown or set, 1 when no session is the room's. With no --room, this session's room.
    """
    from claude_code_tts.roomvoice import NotApplied, describe, room_of, room_voice, set_room_voice
    from claude_code_tts.state import pause_source

    room = args.room or room_of(get_session_id())
    if args.action == "show":
        view = room_voice(room)
    else:
        try:
            view = set_room_voice(room, args.action == "on", source=pause_source(f"claude-tts voice {args.action}"))
        except NotApplied as e:
            _voice_not_applied(e.outcome)
            return
    if view is None:
        _no_such_room(room)
        return
    if args.json:
        print(json.dumps(view, indent=2))
        return
    print(describe(view))
    for s in view["sessions"]:
        print(f"  {s['session']}: {'muted' if s['muted'] else 'on'}")


def cmd_mute(args: argparse.Namespace) -> None:
    """Mute TTS for this session, one room's sessions (--room), or all sessions."""
    config = load_raw_config()
    if not config:
        print(f"Config file not found: {TTS_CONFIG_FILE}")
        print("Run claude-tts-install first")
        sys.exit(1)

    if getattr(args, "room", None):
        _set_room_muted(args.room, True)
        return

    claude_sid = _claude_session_arg(args)
    if claude_sid:
        _set_claude_session_muted(claude_sid, True)
        return

    if getattr(args, "all", False):
        from claude_code_tts import mutes
        from claude_code_tts.state import pause_source

        # Every session, the global mute and the default, and an empty let-through list under a
        # person's hold, in one operation of the mute authority (mutes.py, 9.100.0).
        out = mutes.run({"op": "all", "muted": True, "source": pause_source("claude-tts mute --all")})
        if not out.get("ok"):
            _voice_not_applied(out)
            return
        count = out["result"]["sessions"]
        listed = out["result"]["off_list"]
        print(f"All sessions muted ({count} sessions + global default).")
        if listed:
            print(f"Taken off the hold's let-through list: {', '.join(str(r) for r in listed)}")
        print("")
        print("Every Claude session is now silent.")
        print("")
        print("Use /tts-unmute to restore voice for a specific session.")
        return

    from claude_code_tts.state import pause_source

    sid = get_session_id(for_write=True)
    # The mute and its let-through list move are one operation (a muted room is never on the
    # list, 9.98.0), applied by the mute authority (mutes.py, 9.100.0).
    out = set_session_muted(sid, True, pause_source("claude-tts mute"))
    if not out.get("ok"):
        _voice_not_applied(out)
        return
    gone = out["result"]["off_list"]
    print(f"Session muted: {sid}")
    if gone:
        print(f"Taken off the hold's let-through list: {', '.join(gone)}")
    print("")
    print("This session will no longer speak.")
    print("Other Claude sessions are unaffected.")
    print("")
    print("Use /tts-unmute to restore voice.")


def cmd_unmute(args: argparse.Namespace) -> None:
    """Unmute TTS for this session, one room's sessions (--room), or every session and the default with --all."""
    if not TTS_CONFIG_FILE.exists():
        print(f"Config file not found: {TTS_CONFIG_FILE}")
        print("Run claude-tts-install first")
        sys.exit(1)

    if getattr(args, "room", None):
        _set_room_muted(args.room, False)
        return

    claude_sid = _claude_session_arg(args)
    if claude_sid:
        _set_claude_session_muted(claude_sid, False)
        return

    if getattr(args, "all", False):
        from claude_code_tts import mutes

        out = mutes.run({"op": "all", "muted": False})
        if not out.get("ok"):
            _voice_not_applied(out)
            return
        count = out["result"]["sessions"]
        print(f"All sessions unmuted ({count} session flags cleared + global default).")
        print("")
        print("Every Claude session speaks, and new ones start speaking.")
        print("Use /tts-mute in a session to silence just that one.")
        return

    sid = get_session_id(for_write=True)
    out = set_session_muted(sid, False)
    if not out.get("ok"):
        _voice_not_applied(out)
        return
    print(f"Session unmuted: {sid}")
    print("")
    print("This session will now speak.")
    print("Other Claude sessions are unaffected.")


def cmd_speed(args: argparse.Namespace) -> None:
    """Show or set speech speed."""
    sid = get_session_id(for_write=True)
    config = load_raw_config()

    value = args.value
    if not value:
        # Show current speed
        session_data = session_read(sid)
        session_speed = session_data.get("speed")
        session_persona = session_data.get("persona", "")

        if not session_persona:
            project_personas = config.get("project_personas", {})
            effective_persona = project_personas.get(
                sid, config.get("active_persona", "default")
            )
        else:
            effective_persona = session_persona

        personas = config.get("personas", {})
        persona_speed = personas.get(effective_persona, {}).get("speed", 2.0)

        if session_speed is not None:
            print(f"Speed:   {session_speed}x (session override)")
            print(f"Default: {persona_speed}x (from {effective_persona})")
        else:
            print(f"Speed: {persona_speed}x (from {effective_persona})")
        print("")
        print("Usage: /tts-speed <value|reset>")

    elif value == "reset":
        session_del(sid, "speed")

        session_data = session_read(sid)
        session_persona = session_data.get("persona", "")
        if not session_persona:
            project_personas = config.get("project_personas", {})
            effective_persona = project_personas.get(
                sid, config.get("active_persona", "default")
            )
        else:
            effective_persona = session_persona

        personas = config.get("personas", {})
        persona_speed = personas.get(effective_persona, {}).get("speed", 2.0)
        print(f"Speed reset to persona default: {persona_speed}x")

    else:
        try:
            speed_val = float(value)
        except ValueError:
            print(f"Invalid speed: {value} (must be a number)")
            sys.exit(1)

        if speed_val < 0.5 or speed_val > 4.0:
            print(f"Speed out of range: {value} (must be 0.5-4.0)")
            sys.exit(1)

        if getattr(args, "default", False):
            # Persona-level: the speed every session gets unless it overrides.
            changed = set_default_speed(speed_val, all_personas=getattr(args, "all", False), session_id=sid)
            if not changed:
                print("No persona found to update")
                sys.exit(1)
            print(f"Default speed set to {value}x for: {', '.join(changed)}")
            return

        session_set(sid, "speed", speed_val)
        print(f"Speed set to {value}x")


def set_default_speed(speed: float, all_personas: bool = False, session_id: str = "") -> list[str]:
    """Write `speed` onto personas in config.json and return the names changed.

    With all_personas, every persona changes. Otherwise only the persona this
    session would use: its session persona, else the project persona, else
    the active persona. Persona speed is what a session inherits, so this is
    the "default speed" knob; the installer's --default-speed uses it too.
    """
    config = load_raw_config()
    personas = config.get("personas", {})
    if not personas:
        return []
    if all_personas:
        names = list(personas)
    else:
        session_persona = session_read(session_id).get("persona", "") if session_id else ""
        name = session_persona or config.get("project_personas", {}).get(
            session_id, config.get("active_persona", "")
        )
        if name not in personas:
            return []
        names = [name]
    for name in names:
        personas[name]["speed"] = speed
    save_raw_config(config)
    return names


def _claude_session_arg(args: argparse.Namespace) -> str:
    """The Claude session id `--here` or `--session ID` names, or "" when neither was given.

    `--here` reads the pin the hooks write at each prompt. Exits 1 when there is no pin and 2
    for an id that is not one.
    """
    from claude_code_tts.config import claude_name_path
    from claude_code_tts.session import read_pinned_claude_session

    if not (getattr(args, "session", None) or getattr(args, "here", False)):
        return ""
    claude_sid = (getattr(args, "session", None) or read_pinned_claude_session() or "").strip()
    if not claude_sid:
        print("No Claude session id pinned here yet (the hook pins it at each prompt); pass --session ID")
        sys.exit(1)
    if claude_name_path(claude_sid) is None:
        print(f"Not a Claude session id: {claude_sid!r}")
        sys.exit(2)
    return claude_sid


def _set_claude_session_muted(claude_sid: str, muted: bool) -> None:
    """`mute|unmute --here|--session ID`: one Claude session, not its room."""
    from claude_code_tts.config import set_claude_session_own

    set_claude_session_own(claude_sid, "muted", muted)
    if muted:
        print(f"Claude session muted: {claude_sid}")
        print("Its replies are not spoken; its room and the room's other sessions are unaffected.")
    else:
        print(f"Claude session unmuted: {claude_sid}")
        print("It speaks as its room does (a muted room stays muted: claude-tts unmute for that).")


def cmd_name(args: argparse.Namespace) -> None:
    """Show or set the name this session says for itself when it takes the floor.

    With `queue.speaker_transition` set to "announce" or "chime+announce", the session says a
    line for itself when the speaker changes, made by the first `speaker_lines` rule in config
    that matches its id (speakerline.py), else "<name or project> says:". The name is a session
    key, so a rebuilt session inherits it the way it inherits its persona, and the voice card
    carries it. This prints which rule matched and every rule that was skipped and why.

    `--here` or `--session ID` names one Claude session instead of the room: a second session
    awake in the room says its own name, and the room's stays for the others (JMO 11-09, two
    sessions of one room answered in one voice). It is keyed by Claude Code's session id, so a
    /clear starts unnamed; the hook pins the id for `--here` at every prompt.
    """
    from claude_code_tts.config import claude_session_name, set_claude_session_name
    from claude_code_tts.filter import pronounce
    from claude_code_tts.speakerline import speak_line

    sid = get_session_id(for_write=True)
    value = (args.name or "").strip()
    claude_sid = _claude_session_arg(args)
    if len(value) > 64:
        print("A name is 64 characters at most")
        sys.exit(1)
    if value.lower() == "reset":
        if claude_sid:
            set_claude_session_name(claude_sid, "")
            print(f"Name cleared for Claude session {claude_sid}; it says the room's name again")
        else:
            session_set(sid, "name", "")
            print("Name cleared")
    elif value:
        if claude_sid:
            set_claude_session_name(claude_sid, value)
            print(f"Name set for Claude session {claude_sid}: {value}")
        else:
            session_set(sid, "name", value)
            print(f"Name set: {value}")
    room_name = str(session_read(sid).get("name") or "")
    own = claude_session_name(claude_sid) if claude_sid else ""
    name = own or room_name
    spoken = speak_line({"session_id": sid, "name": name, "project": sid}, load_raw_config().get("speaker_lines"))
    print(f"Name:     {name or '(none)'}")
    if claude_sid:
        print(f"Session:  {claude_sid}: {'its own name' if own else 'no name of its own'}; the room's is {room_name or '(none)'}")
    for key, val in spoken.fields.items():
        print(f"{key.capitalize() + ':':<10}{val}")
    print(f"Rule:     {spoken.rule or '(none matched: <name or project> says:)'}")
    for why in spoken.skipped:
        print(f"Skipped:  {why}")
    print(f"Says:     {spoken.line}")
    said = pronounce(spoken.line, load_raw_config().get("pronounce"))
    if said != spoken.line:
        print(f"Said as:  {said} (claude-tts pronounce)")
    transition = load_raw_config().get("queue", {}).get("speaker_transition", "chime")
    if transition not in ("announce", "chime+announce"):
        print(f"Heard:    not yet; queue.speaker_transition is {transition!r}, set it to \"chime+announce\" to hear it")
    if not value:
        print("")
        print("Usage: /tts-name <name|reset>")


def cmd_pronounce(args: argparse.Namespace) -> None:
    """Show or set how a word is said: the config's `pronounce` map, for every voice and session.

    The daemon replaces each listed word, whole and in any case, before any engine sees the
    text (filter.pronounce), so a coined name like "kubectl" is said "cube control" in
    replies and in speaker lines alike. Read at each synthesis: no restart.
    """
    from claude_code_tts.filter import pronounce

    config = load_raw_config()
    stored = config.get("pronounce")
    table: dict[str, str] = stored if isinstance(stored, dict) else {}
    word = (args.word or "").strip()
    if args.remove:
        if not word:
            print("Name the word to remove: claude-tts pronounce WORD --remove")
            sys.exit(2)
        match = next((k for k in table if k.lower() == word.lower()), None)
        if match is None:
            print(f"No pronunciation for {word!r}")
            sys.exit(1)
        del table[match]
        config["pronounce"] = table
        save_raw_config(config)
        print(f"Removed: {match}")
    elif word and args.said is not None:
        said = args.said.strip()
        if not said or len(said) > 200 or any(c.isspace() for c in word):
            print("A word is one token with no spaces; how it is said is 1 to 200 characters")
            sys.exit(2)
        for k in [k for k in table if k.lower() == word.lower()]:
            del table[k]
        table[word] = said
        config["pronounce"] = table
        save_raw_config(config)
        print(f"Set: {word} -> {said}")
    elif word:
        print(f"{word} is said: {pronounce(word, table)}")
        return
    if not table:
        print("No pronunciations. Add one: claude-tts pronounce WORD 'how it is said'")
        return
    for k in sorted(table, key=str.lower):
        print(f"{k:<24} {table[k]}")


def cmd_persona(args: argparse.Namespace) -> None:
    """Show or set voice persona."""
    sid = get_session_id(for_write=True)
    config = load_raw_config()
    if not config:
        print("No config file found")
        sys.exit(1)

    personas = config.get("personas", {})
    name = args.name

    if name in ("add", "remove"):
        _persona_edit(args, config, sid)
        return

    if args.project:
        if not name:
            project_persona = config.get("project_personas", {}).get(sid, "")
            if project_persona:
                print(f"Project persona: {project_persona}")
            else:
                print("No project persona set")
                print("Use: /tts-persona --project <name>")
            return

        if name == "reset":
            pp = config.get("project_personas", {})
            pp.pop(sid, None)
            if pp:
                config["project_personas"] = pp
            else:
                config.pop("project_personas", None)
            save_raw_config(config)
            print("Project persona cleared")
            return

        if name not in personas:
            print(f"Persona not found: {name}")
            print("")
            print("Available personas:")
            for p in sorted(personas):
                print(f"  {p}")
            sys.exit(1)

        pp = config.get("project_personas", {})
        pp[sid] = name
        config["project_personas"] = pp
        save_raw_config(config)

        if args.session:
            session_set(sid, "persona", name)
            print(f"Project and session persona set to: {name}")
        else:
            print(f"Project persona set to: {name}")
            print("(This will be used by default for all sessions in this project)")
        return

    if not name or name == "list":
        # List personas
        print("Personas:")
        for key, val in personas.items():
            desc = val.get("description", "No description")
            print(f"  {key}: {desc}")
        print("")

        global_persona = config.get("active_persona", "default")
        project_persona = config.get("project_personas", {}).get(sid, "")
        session_data = session_read(sid)
        session_persona = session_data.get("persona", "")

        print(f"Global:  {global_persona}")
        print(f"Project: {project_persona or '(none)'}")
        print(f"Session: {session_persona or '(using project or global)'}")

        effective = global_persona
        if project_persona:
            effective = project_persona
        if session_persona:
            effective = session_persona
        print("")
        print(f"Effective: {effective}")

    elif name == "reset":
        session_del(sid, "persona")

        project_persona = config.get("project_personas", {}).get(sid, "")
        global_persona = config.get("active_persona", "default")

        if project_persona:
            print("Session persona cleared")
            print(f"Effective: {project_persona} (project default)")
        else:
            print("Session persona cleared")
            print(f"Effective: {global_persona} (global default)")

    else:
        if name not in personas:
            print(f"Persona not found: {name}")
            print("")
            print("Available personas:")
            for p in sorted(personas):
                print(f"  {p}")
            sys.exit(1)

        session_set(sid, "persona", name)
        print(f"Persona set to: {name}")


PERSONA_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def _persona_edit(args: argparse.Namespace, config: dict, sid: str) -> None:
    """`persona add <name> [--voice ...]` and `persona remove <name>`.

    Writes the same persona shape the installer seeds, so a room can create
    its own voice without hand-editing config.json (asked by the house room,
    2026-09-23). Voice models are checked on this machine only as a note: the
    daemon may run elsewhere, and it already says when a voice is missing.
    """
    personas = config.setdefault("personas", {})
    target = args.target
    if not target:
        if args.name == "add":
            print("Usage: claude-tts persona add <name> [--voice MODEL] [--speed X] [--description TEXT]")
        else:
            print("Usage: claude-tts persona remove <name> [--force]")
        sys.exit(2)

    if args.name == "remove":
        if target not in personas:
            print(f"Persona not found: {target}")
            sys.exit(1)
        project_refs = sorted(k for k, v in config.get("project_personas", {}).items() if v == target)
        if config.get("active_persona") == target:
            print(f"{target} is the global persona (active_persona); pick another first")
            sys.exit(1)
        if project_refs and not args.force:
            print(f"{target} is the project persona for: {', '.join(project_refs)}")
            print("Use --force to remove it and clear those projects")
            sys.exit(1)
        for key in project_refs:
            config["project_personas"].pop(key, None)
        if "project_personas" in config and not config["project_personas"]:
            config.pop("project_personas")
        personas.pop(target)
        save_raw_config(config)
        print(f"Persona removed: {target}")
        for key in project_refs:
            print(f"  cleared project persona for {key}")
        return

    if not PERSONA_NAME_RE.match(target):
        print(f"Persona names are lowercase letters, digits, '.', '_' or '-', starting with a letter or digit: {target}")
        sys.exit(2)
    if target in personas and not args.force:
        print(f"Persona exists: {target}")
        print(json.dumps(personas[target], indent=2))
        print("Use --force to overwrite it")
        sys.exit(1)

    speed = args.speed if args.speed is not None else 2.0
    if not 0.5 <= speed <= 4.0:
        print(f"Speed must be between 0.5 and 4.0: {speed}")
        sys.exit(2)

    entry: dict[str, Any] = {
        "description": args.description or f"Added by claude-tts persona add on {time.strftime('%Y-%m-%d')}",
        "voice": args.voice or DEFAULT_VOICE,
        "speed": speed,
        "speed_method": args.speed_method or "playback",
        "max_chars": args.max_chars if args.max_chars is not None else 10000,
        "ai_type": "claude",
    }
    if args.kokoro:
        entry["voice_kokoro"] = args.kokoro
    if args.sherpa:
        entry["voice_sherpa"] = args.sherpa
        if args.speaker is not None:
            entry["speaker_sherpa"] = args.speaker
    elif args.speaker is not None:
        if not args.voice:
            print("--speaker picks a voice inside a multi-speaker model; give --voice MODEL or --sherpa MODEL with it")
            sys.exit(2)
        if args.speaker < 0:
            print(f"--speaker is a speaker id, 0 or more: {args.speaker}")
            sys.exit(2)
        meta_path = VOICES_DIR / f"{entry['voice']}.onnx.json"
        try:
            num_speakers = int(json.loads(meta_path.read_text()).get("num_speakers", 1))
        except (OSError, ValueError, AttributeError):
            num_speakers = 0  # model not installed here; the daemon's machine may have it
        if num_speakers and args.speaker >= num_speakers:
            print(f"{entry['voice']} has {num_speakers} speaker(s), ids 0-{num_speakers - 1}: {args.speaker}")
            sys.exit(2)
        entry["speaker_piper"] = args.speaker
    if args.mlx:
        from claude_code_tts.mlx_catalog import CATALOG, default_lang_for, resolve_model
        entry["voice_mlx"] = resolve_model(args.mlx)
        catalog = CATALOG.get(args.mlx)
        voice = args.mlx_voice or (catalog["default_voice"] if catalog else "")
        lang = args.mlx_lang or default_lang_for(args.mlx, voice)
        if voice:
            entry["speaker_mlx"] = voice
        if lang:
            entry["lang_mlx"] = lang
    elif args.mlx_voice or args.mlx_lang:
        print("--mlx-voice and --mlx-lang apply to an mlx model; give --mlx MODEL with them")
        sys.exit(2)

    personas[target] = entry
    if args.project:
        config.setdefault("project_personas", {})[sid] = target
    save_raw_config(config)
    if args.session:
        session_set(sid, "persona", target)

    print(f"Persona {'replaced' if args.force and target in personas else 'added'}: {target}")
    print(json.dumps(entry, indent=2))
    if args.project:
        print(f"Project persona for {sid} set to {target}")
    if args.session:
        print(f"Session persona set to {target}")

    if args.voice and not (VOICES_DIR / f"{args.voice}.onnx").is_file():
        print(f"Note: {args.voice} is not installed on this machine ({VOICES_DIR}).")
        print(f"      Where the daemon runs: claude-tts-install --voice {args.voice}")
    if args.sherpa and not (SHERPA_MODELS_DIR / args.sherpa).is_dir():
        print(f"Note: sherpa model {args.sherpa} is not under {SHERPA_MODELS_DIR} on this machine.")
    if args.mlx:
        from claude_code_tts.config import MLX_VENV_DIR
        if not (MLX_VENV_DIR / "bin" / "python").is_file():
            print("Note: the mlx backend is not enabled on this machine (claude-tts-install --enable-mlx).")
        elif not _hf_model_cached(entry["voice_mlx"]):
            print(f"Note: {entry['voice_mlx']} is not fetched yet: claude-tts mlx pull {args.mlx}")


def cmd_intermediate(args: argparse.Namespace) -> None:
    """Toggle intermediate speech."""
    if not TTS_CONFIG_FILE.exists():
        print(f"Config file not found: {TTS_CONFIG_FILE}")
        print("Run claude-tts-install first")
        sys.exit(1)

    sid = get_session_id(for_write=True)

    if args.action == "on":
        session_set(sid, "intermediate", True)
        print(f"Intermediate speech enabled for: {sid}")
        print("")
        print("You will hear narration between tool calls.")
    elif args.action == "off":
        session_set(sid, "intermediate", False)
        print(f"Intermediate speech disabled for: {sid}")
        print("")
        print("Only final responses will be spoken.")
        print("Use /tts-intermediate on to restore.")
    else:
        session_data = session_read(sid)
        intermediate = session_data.get("intermediate", True)
        if intermediate:
            print("Intermediate speech: ENABLED (hearing all narration)")
        else:
            print("Intermediate speech: DISABLED (final responses only)")
        print("")
        print("Commands:")
        print("  /tts-intermediate on   - Hear narration between tool calls")
        print("  /tts-intermediate off  - Only hear final responses")


def cmd_cleanup(args: argparse.Namespace) -> None:
    """Remove stale session entries."""
    projects_dir = Path.home() / ".claude" / "projects"
    if not projects_dir.is_dir():
        print("No Claude projects directory found")
        return

    stale = []
    active = []
    if TTS_SESSIONS_DIR.is_dir():
        for sf in TTS_SESSIONS_DIR.glob("*.json"):
            sid = sf.stem
            if (projects_dir / sid).is_dir():
                active.append(sid)
            else:
                stale.append((sid, sf))

    # Check legacy config.json entries
    legacy_stale = []
    config = load_raw_config()
    for sid in config.get("sessions", {}):
        if not (projects_dir / sid).is_dir():
            legacy_stale.append(sid)

    print(f"Active sessions: {len(active)}")
    print(f"Stale sessions:  {len(stale)} (sessions.d) + {len(legacy_stale)} (legacy config.json)")

    total = len(stale) + len(legacy_stale)
    if total == 0:
        print("")
        print("Nothing to clean up.")
        return

    print("")
    print("Stale sessions (project directories no longer exist):")
    for sid, _ in stale:
        print(f"  - {sid} (sessions.d)")
    for sid in legacy_stale:
        print(f"  - {sid} (config.json legacy)")

    if args.dry_run:
        print("")
        print("(dry run - no changes made)")
        return

    print("")
    try:
        reply = input(f"Remove these {total} stale session(s)? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled")
        return

    if reply.strip().lower() != "y":
        print("Cancelled")
        return

    for sid, sf in stale:
        try:
            content = sf.read_text()
            debug(f"Cleanup: removing {sid} | restore: echo '{content}' > {sf}")
            sf.unlink()
        except OSError:
            pass

    if legacy_stale:
        sessions = config.get("sessions", {})
        for sid in legacy_stale:
            sessions.pop(sid, None)
        if sessions:
            config["sessions"] = sessions
        else:
            config.pop("sessions", None)
        save_raw_config(config)

    print(f"Removed {total} stale session(s)")

    # Also sweep stale session pin files (claude PIDs that no longer exist)
    from claude_code_tts.session import cleanup_stale_pins
    pin_count = cleanup_stale_pins()
    if pin_count:
        print(f"Removed {pin_count} stale session pin(s)")


def cmd_sounds(args: argparse.Namespace) -> None:
    """Toggle or configure notification sounds."""
    config = load_raw_config()
    if not config:
        print(f"No config file found at {TTS_CONFIG_FILE}")
        print("Run claude-tts-install first")
        sys.exit(1)

    sounds = config.get("sounds", {})
    play_sound = Path.home() / ".claude" / "hooks" / "play-sound.sh"

    if args.action == "on":
        sounds["enabled"] = True
        config["sounds"] = sounds
        save_raw_config(config)
        print("Notification sounds enabled")
        if play_sound.exists() and os.access(play_sound, os.X_OK):
            subprocess.Popen([str(play_sound), "unmuted"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    elif args.action == "off":
        sounds["enabled"] = False
        config["sounds"] = sounds
        save_raw_config(config)
        print("Notification sounds disabled")

    elif args.action == "test":
        if play_sound.exists() and os.access(play_sound, os.X_OK):
            subprocess.run([str(play_sound), "unmuted"])
            print("Test sound played")
        else:
            print(f"Sound player not found at {play_sound}")

    else:
        enabled = sounds.get("enabled", False)
        volume = sounds.get("volume", 0.5)
        if enabled:
            print(f"Sounds: ENABLED (volume: {volume})")
        else:
            print("Sounds: DISABLED")
        print("")
        events = sounds.get("events", {})
        if events:
            print("Event sounds:")
            for key, val in events.items():
                print(f"  {key}: {val or 'none'}")
        print("")
        print("Commands:")
        print("  /tts-sounds on    - Enable notification sounds")
        print("  /tts-sounds off   - Disable notification sounds")
        print("  /tts-sounds test  - Play a test beep")


def cmd_random(args: argparse.Namespace) -> None:
    """Generate a random TTS persona."""
    config = load_raw_config()
    if not config:
        print("No config file found")
        sys.exit(1)

    if not VOICES_DIR.is_dir():
        print(f"No voices directory found at {VOICES_DIR}")
        sys.exit(1)

    voices = [f.stem for f in VOICES_DIR.glob("*.onnx")]
    if not voices:
        print(f"No voices found in {VOICES_DIR}")
        sys.exit(1)

    random_voice = random.choice(voices)
    speed_options = [1.8, 1.9, 2.0, 2.1, 2.2]
    random_speed = random.choice(speed_options)
    persona_name = f"random-{int(time.time())}"

    if args.preview:
        print("Would create random persona:")
        print(f"  Voice: {random_voice}")
        print(f"  Speed: {random_speed}x")
        print("")
        print("Available voices:")
        for v in sorted(voices):
            print(f"  {v}")
        return

    personas = config.get("personas", {})
    personas[persona_name] = {
        "description": "Randomly generated persona",
        "voice": random_voice,
        "speed": random_speed,
        "speed_method": "playback",
        "max_chars": 10000,
        "ai_type": "claude",
    }
    config["personas"] = personas
    save_raw_config(config)

    sid = get_session_id(for_write=True)
    session_set(sid, "persona", persona_name)

    print("Random persona applied:")
    print(f"  Voice: {random_voice}")
    print(f"  Speed: {random_speed}x")
    print(f"  Persona: {persona_name}")


# Vibe notes for known voice models, used by `claude-tts personas` to give
# sibling Claude sessions enough texture to pick a voice they like. Keep this
# brief — descriptive language, not marketing copy. Unknown models fall back
# to the model id.
_VOICE_VIBES: dict[str, str] = {
    "en_US-hfc_male-medium": "American male, neutral and crisp; the original chipmunky Claude when sped up",
    "en_US-joe-medium": "American male, low and authoritative; clean at any speed",
    "en_US-ryan-medium": "American male, deeper and smooth; use playback speed only (length_scale breaks it)",
    "en_US-lessac-medium": "American male, warm and measured; library-narration energy",
    "en_US-libritts_r-medium": "Multi-speaker American (904 voices); pick a speaker id for variety",
    "en_US-amy-medium": "American female, bright and clear",
    "en_US-kristin-medium": "American female, calm and articulate",
    "en_US-ljspeech-medium": "American female, classic dataset voice; even-toned",
    "en_GB-northern_english_male-medium": "British (northern English) male, warm and dry; the Connery vibe",
    "en_GB-alan-medium": "British male, distinguished and steady",
    "en_GB-jenny_dioco-medium": "British female, conversational",
}


def _persona_vibe(voice: str) -> str:
    """Return a short descriptor for a voice model id."""
    return _VOICE_VIBES.get(voice, voice)


def cmd_voices(args: argparse.Namespace) -> None:
    """Every provider, what it offers, what is installed, who uses it, and how to hear one.

    JMO's question on 2026-09-29: how do friends find out what voices they can
    choose from which providers? One answer, in one place.
    """

    if args.clashes:
        sys.exit(_print_voice_clashes())
    if args.rooms:
        sys.exit(_print_rooms_table())

    from claude_code_tts.config import MLX_VENV_DIR
    from claude_code_tts.install import AVAILABLE_VOICES
    from claude_code_tts.mlx_catalog import CATALOG

    config = load_raw_config()
    personas = config.get("personas", {})

    def users(key: str, value: str) -> str:
        names = sorted(n for n, pc in personas.items() if str(pc.get(key, "")) == value)
        return f"    <- persona {', '.join(names)}" if names else ""

    print("Voices by provider. Installed means it can play now; hear one with the command shown.")
    print("Pick one for yourself: claude-tts persona add <name> ... --project   (see /tts-personas)")

    # --- Piper ---
    print()
    print(f"Piper (always available; models in {VOICES_DIR})")
    installed = sorted(VOICES_DIR.glob("*.onnx")) if VOICES_DIR.is_dir() else []
    catalog = {name: (gender, quality, desc) for name, gender, quality, desc, _path in AVAILABLE_VOICES}
    if not installed:
        print("  no voices installed: claude-tts-install --voice en_US-hfc_male-medium")
    for onnx in installed:
        name = onnx.stem
        speakers = ""
        meta = onnx.with_suffix(".onnx.json")
        try:
            n = int(json.loads(meta.read_text()).get("num_speakers", 1)) if meta.is_file() else 1
            if n > 1:
                speakers = f", {n} speakers (claude-tts audition --voice {name} --speakers 20)"
        except (OSError, ValueError):
            pass
        gender, quality, desc = catalog.get(name, ("", "", ""))
        about = f"  {desc}" if desc else ""
        print(f"  {name}{about}{speakers}{users('voice', name)}")
    not_installed = [n for n in catalog if n not in {o.stem for o in installed}]
    if not_installed:
        print(f"  + {len(not_installed)} more in the catalog: claude-tts-install --voice <name>; names: {', '.join(not_installed[:6])}{', ...' if len(not_installed) > 6 else ''}")
    print("  hear:  claude-tts audition            claude-tts speak --voice <name> \"hello\"")

    # --- Kokoro via swift-kokoro ---
    print()
    if shutil.which("swift-kokoro"):
        try:
            out = subprocess.run(["swift-kokoro", "--list-voices"], capture_output=True, text=True, timeout=15).stdout
            names = [line.strip() for line in out.splitlines() if line.strip()]
        except (subprocess.SubprocessError, OSError):
            names = []
        print(f"Kokoro via swift-kokoro ({len(names)} voices; persona key voice_kokoro, blends via voice_kokoro_blend)")
        for v in names:
            print(f"  {v}{users('voice_kokoro', v)}")
        print("  hear:  claude-tts audition --kokoro [--filter am_,bf_]")
    else:
        print("Kokoro via swift-kokoro: not installed (optional; the mlx backend below runs Kokoro on Apple silicon)")

    # --- sherpa-onnx ---
    print()
    sherpa_ready = (SHERPA_MODELS_DIR.parent / "venvs" / "sherpa" / "bin" / "python").is_file()
    models = sorted(d for d in SHERPA_MODELS_DIR.iterdir() if d.is_dir()) if SHERPA_MODELS_DIR.is_dir() else []
    print(f"sherpa-onnx ({'venv ready' if sherpa_ready else 'not enabled: claude-tts-install --enable-sherpa'}; models in {SHERPA_MODELS_DIR})")
    if not models:
        print("  no models installed: claude-tts sherpa list   (shows what can be fetched)")
    for d in models:
        print(f"  {d.name}{users('voice_sherpa', d.name)}")
    if models:
        print("  hear:  claude-tts speak --voice-sherpa <model> [--speaker-sherpa N] \"hello\"")

    # --- mlx-audio ---
    print()
    mlx_ready = (MLX_VENV_DIR / "bin" / "python").is_file()
    print(f"mlx-audio ({'venv ready' if mlx_ready else 'not enabled: claude-tts-install --enable-mlx (Apple silicon)'})")
    for entry in CATALOG.values():
        cached = _hf_model_cached(entry["hf_repo"])
        state = "cached" if cached else f"not fetched: claude-tts mlx pull {entry['id']}"
        voices = f"{len(entry['voices'])} named voices" if entry["voices"] else entry["voices_hint"]
        print(f"  {entry['id']}  {entry['hf_repo']}  [{state}]  {voices}, {entry['license_weights']}{users('voice_mlx', entry['hf_repo'])}")
    print("  hear:  claude-tts audition --mlx kokoro [--filter bm_,am_]     claude-tts speak --voice-mlx kokoro --speaker-mlx af_heart \"hello\"")
    print("  more:  claude-tts mlx list-available   claude-tts mlx status")

    # --- Who sounds like whom ---
    print()
    print("Sessions and their voices (persona from the session, else the project, else active_persona):")
    swift_kokoro = bool(shutil.which("swift-kokoro"))
    rows = [(r["session"], r["persona"], r["from"], r["voice"]) for r in _session_voices(config, swift_kokoro)]
    if not rows:
        print("  none yet")
    by_voice: dict[str, list[str]] = {}
    for sid, _persona, _source, voice in rows:
        by_voice.setdefault(voice, []).append(sid)
    for sid, persona, source, voice in rows:
        others = len(by_voice[voice]) - 1
        clash = f"  SAME VOICE as {others} other session{'s' if others > 1 else ''}" if others else ""
        print(f"  {sid}")
        print(f"      {persona} ({source}) -> {voice}{clash}")
    if any(len(v) > 1 for v in by_voice.values()):
        print()
        print("  To give a session its own voice, from any machine that shares ~/.claude-tts:")
        print("    claude-tts persona add <name> --mlx kokoro --mlx-voice bm_george     # or --voice <piper name>")
        print("    CLAUDE_TTS_SESSION=<session id above> claude-tts persona <name> --project")
        print("  or inside that session: /tts-persona <name>")

    print()
    print("Notes on how they sound: docs/voice-notes.md in the repo.")

    shared = sum(len(names) for names in _voice_clashes(personas, swift_kokoro).values())
    if shared:
        print()
        print(f"{shared} personas sound the same as another persona: claude-tts voices --clashes")


def _session_voices(config: dict, swift_kokoro: bool, extra: set[str] | None = None) -> list[dict[str, str]]:
    """Each session's resolved voice, in session order, without writing anything.

    The sessions are project_personas, sessions.d and `extra`; the persona is the session
    file's, else project_personas', else active_persona, the order load_config uses.
    """
    personas = config.get("personas", {})
    project_personas = config.get("project_personas", {})
    active = config.get("active_persona", "claude-prime")
    sids = set(project_personas) | (extra or set())
    if TTS_SESSIONS_DIR.is_dir():
        sids.update(sf.stem for sf in TTS_SESSIONS_DIR.glob("*.json"))
    rows = []
    for sid in sorted(sids):
        data = session_read(sid)
        persona = data.get("persona") or project_personas.get(sid) or active
        source = "session" if data.get("persona") else ("project" if project_personas.get(sid) else "default")
        known = persona in personas
        rows.append({
            "session": sid,
            "name": str(data.get("name") or "").strip(),
            "persona": persona,
            "from": source,
            "voice": _voice_identity(personas[persona], swift_kokoro) if known else "? (no such persona)",
            "placeholder": "true" if known and personas[persona].get("placeholder") is True else "false",
        })
    return rows


# `claude-tts voices --rooms`: a reader (hear's Voices view) parses these by name, so a column
# is only ever added at the end; docs/voice-card.md is the contract.
ROOMS_COLUMNS = ("session", "kind", "name", "persona", "from", "voice", "placeholder", "shares")


def _print_rooms_table() -> int:
    """One TSV row per session the daemon knows, with its resolved voice. Read-only."""
    from claude_code_tts.config import VOICE_CARDS_DIR

    config = load_raw_config()
    cards = {c.stem for c in VOICE_CARDS_DIR.glob("*.json")} if VOICE_CARDS_DIR.is_dir() else set()
    rows = _session_voices(config, bool(shutil.which("swift-kokoro")), cards)
    by_voice: dict[str, list[str]] = {}
    for r in rows:
        by_voice.setdefault(r["voice"], []).append(r["session"])
    print("\t".join(ROOMS_COLUMNS))
    for r in rows:
        shares = [s for s in by_voice[r["voice"]] if s != r["session"]]
        fields = {
            **r,
            "kind": "room" if "--" in r["session"] else "directory",
            "shares": ",".join(shares),
        }
        print("\t".join(re.sub(r"[\t\r\n]", " ", fields[c]) or "-" for c in ROOMS_COLUMNS))
    return 0


def _voice_identity(persona: dict, swift_kokoro: bool) -> str:
    """What a persona sounds like on this machine, as one key; two personas with one key are one voice.

    The engine order is tts_speak's: swift-kokoro only when it is installed, then mlx, sherpa,
    Piper. Kokoro is one model (Kokoro-82M) whichever engine runs it, so a preset compares the
    same under swift-kokoro and under mlx-audio. Speed is left out on purpose: the same voice
    faster is still the voice a listener mistakes for the other friend. A pitch filter changes
    the sound, so it is part of the key.
    """
    blend = persona.get("voice_kokoro_blend") or ""
    kokoro = persona.get("voice_kokoro") or ""
    mlx = persona.get("voice_mlx") or ""
    speaker_mlx = persona.get("speaker_mlx") or ""
    sherpa = persona.get("voice_sherpa") or ""
    if swift_kokoro and blend:
        key = f"kokoro blend {blend}"
    elif swift_kokoro and kokoro:
        key = f"kokoro {kokoro}"
    elif mlx and speaker_mlx and "kokoro" in mlx.lower():
        key = f"kokoro {speaker_mlx}"
    elif mlx:
        key = f"mlx {mlx} {speaker_mlx}".rstrip()
    elif sherpa:
        speaker = int(persona.get("speaker_sherpa", -1))
        key = f"sherpa {sherpa} speaker {speaker}" if speaker >= 0 else f"sherpa {sherpa}"
    else:
        voice, speaker = persona.get("voice", "en_US-hfc_male-medium"), int(persona.get("speaker_piper", -1))
        key = f"piper {voice} speaker {speaker}" if speaker >= 0 else f"piper {voice}"
    pitch = persona.get("pitch_filter") or ""
    return f"{key} pitch {pitch}" if pitch else key


def _voice_clashes(personas: dict, swift_kokoro: bool) -> dict[str, list[str]]:
    """Voice key to the personas that share it, only where two or more do."""
    groups: dict[str, list[str]] = {}
    for name in sorted(personas):
        groups.setdefault(_voice_identity(personas[name], swift_kokoro), []).append(name)
    return {key: names for key, names in groups.items() if len(names) > 1}


def _print_voice_clashes() -> int:
    """Print every voice two or more personas share, and which sessions speak as each.

    Exit 1 when there is at least one, 0 when every persona sounds like itself. It changes
    nothing: which friend keeps a voice is a person's call, made by ear.
    """
    from claude_code_tts.config import VOICE_CARDS_DIR

    config = load_raw_config()
    clashes = _voice_clashes(config.get("personas", {}), bool(shutil.which("swift-kokoro")))
    speaking: dict[str, list[str]] = {}
    for card in sorted(VOICE_CARDS_DIR.glob("*.json")) if VOICE_CARDS_DIR.is_dir() else []:
        try:
            data = json.loads(card.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("persona"):
            speaking.setdefault(str(data["persona"]), []).append(card.stem)
    if not clashes:
        print("No two personas share a voice.")
        return 0
    print(f"{len(clashes)} voice(s) shared by more than one persona; sessions from the voice cards in {VOICE_CARDS_DIR}")
    for key, names in clashes.items():
        print(f"  {key}")
        for name in names:
            who = speaking.get(name, [])
            print(f"    {name}: {', '.join(who) if who else 'no session speaks as it'}")
    return 1


def cmd_personas(args: argparse.Namespace) -> None:
    """Guide for sibling Claude sessions choosing their own voice persona.

    Distinct from `discover` (which suggests based on repo context). This
    command asks: who do you want to be? Lists every persona with vibe
    notes, audition commands, and how to commit to one for the project.
    """
    config = load_raw_config()
    sid = get_session_id()
    personas = config.get("personas", {})

    include_random = bool(getattr(args, "include_random", False))

    project_persona = config.get("project_personas", {}).get(sid, "")
    global_persona = config.get("active_persona", "default")

    def _is_random(name: str) -> bool:
        return name.startswith("random-")

    visible = {k: v for k, v in personas.items() if include_random or not _is_random(k)}
    hidden_random = sum(1 for k in personas if _is_random(k))

    print("=== PICK YOUR VOICE, SIBLING CLAUDE ===")
    print("")
    print("You're choosing how you'll sound to JMO in this repo. This is your")
    print("identity, not just a setting. Read through, audition any that catch")
    print("your ear, and commit to one for the project.")
    print("")
    print("How this fits with `discover`:")
    print("  - `claude-tts discover`  -> what voice fits THIS REPO's vibe")
    print("  - `claude-tts personas`  -> what voice fits YOU")
    print("  Pick the framing that matches the moment.")
    print("")

    if not visible:
        print("(no personas configured)")
        if hidden_random and not include_random:
            print(f"({hidden_random} random-* personas hidden; pass --include-random to see them)")
        return

    print("=== AVAILABLE PERSONAS ===")
    print("")
    for name in sorted(visible):
        p = visible[name]
        voice = p.get("voice", "default")
        speed = p.get("speed", 1.0)
        ai_type = p.get("ai_type", "claude")
        description = p.get("description", "").strip()
        speaker = p.get("speaker_id")

        marker = ""
        if name == project_persona:
            marker = "  [project]"
        elif name == global_persona and not project_persona:
            marker = "  [global default]"

        print(f"- {name}{marker}")
        if description:
            print(f"    {description}")
        print(f"    voice: {voice}{f' (speaker {speaker})' if speaker is not None else ''}")
        print(f"    speed: {speed}x   ai_type: {ai_type}")
        print(f"    vibe:  {_persona_vibe(voice)}")
        print("")

    if hidden_random and not include_random:
        print(f"({hidden_random} random-* personas hidden; pass --include-random to see them)")
        print("")

    print("=== HOW TO AUDITION ===")
    print("")
    print("Hear a voice model before committing (does NOT change your settings):")
    print("  claude-tts speak --voice <model-id> --speed <x> \"Hello, trying this voice.\"")
    print("  claude-tts speak --voice en_US-libritts_r-medium --speaker 42 \"Multi-speaker test.\"")
    print("")
    print("Cycle through every voice interactively:")
    print("  claude-tts audition")
    print("")

    print("=== HOW TO COMMIT ===")
    print("")
    print("Set as the sticky default for THIS project (recommended):")
    print("  claude-tts persona --project <name>")
    print("")
    print("Set just for this session (resets when session ends):")
    print("  claude-tts persona <name>")
    print("")
    print("Clear the project default:")
    print("  claude-tts persona --project clear")
    print("")

    print("=== CURRENT STATE ===")
    print("")
    session_data = session_read(sid)
    session_persona = session_data.get("persona", "")
    print(f"Global default: {global_persona}")
    print(f"Project:        {project_persona or '(none)'}")
    print(f"Session:        {session_persona or '(using project or global)'}")


def cmd_discover(args: argparse.Namespace) -> None:
    """Gather repo context for persona discovery."""
    config = load_raw_config()
    sid = get_session_id()

    print("=== REPO CONTEXT ===")
    print("")
    print(f"Directory: {os.getcwd()}")
    print(f"Session: {sid}")
    print("")

    for fname in [
        "HOUSE.md", "CLAUDE.md", "AGENTS.md", "README.md", "README", "package.json", "pyproject.toml",
        "Cargo.toml", "go.mod", "build.gradle", "pom.xml", "Makefile",
    ]:
        p = Path(fname)
        if p.is_file():
            print(f"--- {fname} (first 30 lines) ---")
            try:
                lines = p.read_text().splitlines()[:30]
                print("\n".join(lines))
            except OSError:
                pass
            print("")

    print("--- Directory structure ---")
    try:
        entries = sorted(Path(".").iterdir())[:20]
        for e in entries:
            print(e.name)
    except OSError:
        pass
    print("")

    print("=== AVAILABLE PERSONAS ===")
    print("")
    personas = config.get("personas", {})
    if personas:
        for key, val in personas.items():
            voice = val.get("voice", "default")
            speed = val.get("speed", 1.0)
            ai_type = val.get("ai_type", "unset")
            print(f"- {key}: voice={voice}, speed={speed}, ai_type={ai_type}")
    else:
        print("No personas configured")

    print("")
    print("=== CURRENT STATE ===")
    print("")

    session_data = session_read(sid)
    session_persona = session_data.get("persona", "")
    if session_persona:
        current = session_persona
    else:
        project_personas = config.get("project_personas", {})
        current = project_personas.get(sid, config.get("active_persona", "default"))

    print(f"Current persona: {current}")
    project_persona = config.get("project_personas", {}).get(sid, "not set")
    print(f"Project persona: {project_persona}")


def _detect_sherpa_layout(model_dir: Path) -> str:
    """Best-effort layout family detection. Mirrors sherpa_speak._build_tts logic.

    Returns one of: "vits", "kokoro", "matcha", "incomplete".
    """
    has_model = (model_dir / "model.onnx").is_file()
    has_tokens = (model_dir / "tokens.txt").is_file()
    has_voices = (model_dir / "voices.bin").is_file()
    has_am = (model_dir / "am.onnx").is_file()
    has_vocoder = (model_dir / "vocoder.onnx").is_file()

    if has_voices and has_model and has_tokens:
        return "kokoro"
    if has_am and has_vocoder and has_tokens:
        return "matcha"
    if has_model and has_tokens:
        return "vits"
    return "incomplete"


def _dir_size_mb(path: Path) -> int:
    """Sum file sizes under `path`, in megabytes. Returns -1 on error."""
    try:
        total = 0
        for p in path.rglob("*"):
            if p.is_file():
                total += p.stat().st_size
        return total // (1024 * 1024)
    except OSError:
        return -1


def cmd_sherpa(args: argparse.Namespace) -> None:
    """Manage sherpa-onnx models and venv."""
    from claude_code_tts.config import SHERPA_VENV_DIR

    sub = getattr(args, "sherpa_command", None) or "list"

    if sub == "list":
        # Header
        print(f"Sherpa models directory: {SHERPA_MODELS_DIR}")
        venv_status = "ready" if (SHERPA_VENV_DIR / "bin" / "python").is_file() \
            else "NOT bootstrapped (run: claude-tts-install --enable-sherpa)"
        print(f"Sherpa venv:             {venv_status}")
        print()

        if not SHERPA_MODELS_DIR.is_dir() or not any(
            p.is_dir() for p in SHERPA_MODELS_DIR.iterdir()
        ):
            print("No models installed.")
            print()
            print("Browse curated picks:   claude-tts sherpa list-available")
            print("Install a curated pick: claude-tts sherpa install <id>")
            print(f"Or drop a model directory manually under {SHERPA_MODELS_DIR}/<id>/")
            return

        entries = sorted([p for p in SHERPA_MODELS_DIR.iterdir() if p.is_dir()])

        # Column widths
        name_w = max(len("MODEL ID"), max(len(p.name) for p in entries))
        print(f"{'MODEL ID':<{name_w}}  {'LAYOUT':<11}  {'SIZE':<8}  STATUS")
        print(f"{'-' * name_w}  {'-' * 11}  {'-' * 8}  {'-' * 6}")
        for p in entries:
            layout = _detect_sherpa_layout(p)
            size = _dir_size_mb(p)
            size_str = f"{size} MB" if size >= 0 else "?"
            status = "ready" if layout != "incomplete" else "incomplete (missing files)"
            print(f"{p.name:<{name_w}}  {layout:<11}  {size_str:<8}  {status}")
        print()
        print("Test a voice:")
        print('  claude-tts speak --voice-sherpa <id> --speaker-sherpa <n> "hello"')
        return

    if sub == "list-available":
        _print_sherpa_catalog()
        return

    if sub == "install":
        model_id = getattr(args, "model_id", None)
        assume_yes = getattr(args, "yes", False)
        if not model_id:
            print("Usage: claude-tts sherpa install <id>")
            print()
            print("Available ids:")
            from claude_code_tts.sherpa_catalog import list_ids
            for mid in list_ids():
                print(f"  {mid}")
            sys.exit(2)
        sys.exit(_sherpa_install(model_id, assume_yes=assume_yes))

    print(f"Unknown sherpa subcommand: {sub}")
    print("Available: list, list-available, install")
    sys.exit(2)


def _print_sherpa_catalog() -> None:
    """Render the curated picklist as a human-readable table."""
    from claude_code_tts.sherpa_catalog import CATALOG

    if not CATALOG:
        print("No catalog entries.")
        return

    print("Curated, supply-chain-verified sherpa-onnx models.")
    print("Each entry's SHA256 is verified against a locally-computed digest.")
    print()
    for entry in CATALOG.values():
        print(f"  {entry['id']}")
        print(f"    Layout:    {entry['layout']}")
        print(f"    Voices:    {entry['voices']} ({entry['language']})")
        print(f"    Size:      {entry['compressed_bytes'] // (1024*1024)} MB compressed "
              f"→ {entry['extracted_mb']} MB extracted")
        print(f"    License:   {entry['license_weights']} (weights)")
        print(f"    Notes:     {entry['license_notes']}")
        print(f"    Source:    {entry['source_page']}")
        print(f"    Verified:  {entry['verified_date']}")
        print()
    print("Install one with:")
    print("  claude-tts sherpa install <id>")
    print()
    print("Or pass --yes for non-interactive use:")
    print("  claude-tts sherpa install <id> --yes")


# --- Sherpa download / verify / extract ---


def _sha256_file(path: Path, chunk_size: int = 65536) -> str:
    """Compute the hex SHA256 of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _format_bytes(n: int) -> str:
    """Render a byte count as human-readable."""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _download_with_progress(url: str, dest: Path, expected_bytes: int) -> bool:
    """Download `url` to `dest` with a simple progress indicator.

    Returns True on success, False on network/IO failure. Writes to a
    .part file and renames on success so a partial download isn't mistaken
    for a complete one.
    """
    import urllib.error
    import urllib.request

    part = dest.with_suffix(dest.suffix + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    last_pct = -1

    def report(block_num: int, block_size: int, total_size: int) -> None:
        nonlocal last_pct
        downloaded = block_num * block_size
        if total_size > 0:
            pct = min(100, int(downloaded * 100 / total_size))
            # Only redraw on percentage change to avoid terminal spam.
            if pct != last_pct:
                bar_w = 40
                filled = bar_w * pct // 100
                bar = "█" * filled + "░" * (bar_w - filled)
                print(
                    f"\r  [{bar}] {pct:3d}%  "
                    f"{_format_bytes(downloaded)} / {_format_bytes(total_size)}",
                    end="", flush=True,
                )
                last_pct = pct

    try:
        urllib.request.urlretrieve(url, str(part), reporthook=report)
        print()  # newline after progress bar
        part.rename(dest)
        return True
    except (urllib.error.URLError, OSError) as e:
        print()
        print(f"Download failed: {e}")
        part.unlink(missing_ok=True)
        return False


def _extract_tarbz2(archive: Path, dest_parent: Path) -> Path | None:
    """Extract a .tar.bz2 into dest_parent. Returns the path of the
    extracted top-level directory, or None on failure.

    Refuses extraction if the archive contains absolute paths or `..`
    components — basic tarball-bomb defense.
    """
    import tarfile

    try:
        with tarfile.open(archive, "r:bz2") as tar:
            members = tar.getmembers()
            top_levels = set()
            for m in members:
                # Defense in depth against malicious tarballs.
                if m.name.startswith("/") or ".." in Path(m.name).parts:
                    print(f"Refusing to extract suspicious path: {m.name}")
                    return None
                # Top-level dir name (first path component)
                top = Path(m.name).parts[0] if Path(m.name).parts else ""
                if top:
                    top_levels.add(top)

            if len(top_levels) != 1:
                print(f"Archive has {len(top_levels)} top-level dirs, expected 1: "
                      f"{sorted(top_levels)}")
                return None
            top_name = top_levels.pop()

            dest_parent.mkdir(parents=True, exist_ok=True)
            # Python 3.12+ requires explicit filter= arg for tarfile.extractall.
            try:
                tar.extractall(dest_parent, filter="data")
            except TypeError:
                tar.extractall(dest_parent)  # older Python fallback

        return dest_parent / top_name
    except (tarfile.TarError, OSError) as e:
        print(f"Extraction failed: {e}")
        return None


def cmd_mlx(args: argparse.Namespace) -> None:
    """Manage the mlx-audio backend: status, curated models, model download."""
    from claude_code_tts.config import MLX_VENV_DIR
    from claude_code_tts.mlx_catalog import CATALOG, VOICE_REPOS, list_ids, resolve_model

    sub = getattr(args, "mlx_command", None) or "status"
    venv_py = MLX_VENV_DIR / "bin" / "python"

    if sub == "status":
        import platform
        apple = platform.system() == "Darwin" and platform.machine() == "arm64"
        print(f"Platform:   {platform.system()} {platform.machine()} ({'Apple silicon, MLX can run' if apple else 'MLX needs Apple silicon'})")
        if venv_py.is_file():
            from claude_code_tts.install import _spacy_model_present, _verify_mlx_import
            ok, msg = _verify_mlx_import(venv_py)
            print(f"mlx venv:   {MLX_VENV_DIR} ({'mlx-audio ' + msg if ok else 'import failed: ' + msg})")
            if ok:
                present = _spacy_model_present(venv_py)
                if present:
                    state = "present"
                elif present is False:
                    state = "MISSING: rerun claude-tts-install --enable-mlx to fetch it"
                else:
                    state = "unknown"
                print(f"spaCy en:   en_core_web_sm {state} (Kokoro English text processing)")
        else:
            print("mlx venv:   NOT enabled (run: claude-tts-install --enable-mlx)")
        print(f"HF cache:   {_hf_cache_dir()}")
        print()
        print("Catalog models in the cache:")
        for entry in CATALOG.values():
            mark = "cached" if _hf_model_cached(entry["hf_repo"]) else "not fetched"
            print(f"  {entry['id']:<16} {entry['hf_repo']:<52} {mark}")
        config = load_raw_config()
        users = [(n, p.get("voice_mlx"), p.get("speaker_mlx", "")) for n, p in config.get("personas", {}).items() if p.get("voice_mlx")]
        print()
        if users:
            print("Personas on mlx:")
            for name, model, voice in users:
                print(f"  {name}: {model}" + (f" voice {voice}" if voice else ""))
        else:
            print("No persona uses mlx yet: claude-tts persona add <name> --mlx kokoro --mlx-voice af_heart")
        return

    if sub == "list-available":
        print("Curated mlx-audio models. License and size as the Hugging Face model card")
        print("reported them on the date shown; models must be fetched with `claude-tts mlx pull <id>`.")
        print()
        for entry in CATALOG.values():
            print(f"  {entry['id']}")
            print(f"      repo:      {entry['hf_repo']}")
            print(f"      engine:    {entry['engine']}    license: {entry['license_weights']}    size: {entry['size_mb']} MB    checked: {entry['checked']}")
            print(f"      languages: {entry['languages']}")
            print(f"      voices:    {entry['voices_hint']}" + (f" ({len(entry['voices'])} named, `claude-tts audition --mlx {entry['id']}` cycles them)" if entry["voices"] else ""))
            if entry["default_voice"]:
                print(f"      default:   --speaker-mlx {entry['default_voice']}" + (f" --lang-mlx {entry['default_lang']}" if entry["default_lang"] else ""))
            print(f"      {entry['notes']}")
            print()
        return

    if sub == "pull":
        model_id = getattr(args, "model_id", None)
        if not model_id:
            print("Usage: claude-tts mlx pull <catalog id or Hugging Face repo>")
            print("Catalog ids: " + ", ".join(list_ids()))
            sys.exit(2)
        repo = resolve_model(model_id)
        if not venv_py.is_file():
            print(f"mlx venv not enabled at {MLX_VENV_DIR}; run: claude-tts-install --enable-mlx")
            sys.exit(2)
        chosen = CATALOG.get(model_id)
        # The daemon's worker runs offline once the model is cached, so whatever speaking
        # needs comes down here: the model, and the voices when its engine keeps them apart.
        voice_repo = VOICE_REPOS.get(chosen["engine"], "") if chosen else ""
        fetches = [(repo, None)] + ([(voice_repo, ["voices/*.safetensors"])] if voice_repo else [])
        force = getattr(args, "force", False)
        todo = [(r, pats) for r, pats in fetches if force or not _hf_model_cached(r)]
        if not todo:
            print(f"{' and '.join(r for r, _ in fetches)} already in {_hf_cache_dir()} (use --force to refresh)")
            return
        for r, pats in todo:
            if r != repo:
                print(f"Fetching the voices of {repo} from {r} (mlx-audio reads them there) into {_hf_cache_dir()}")
            elif chosen:
                print(f"Fetching {repo} ({chosen['size_mb']} MB, {chosen['license_weights']}) into {_hf_cache_dir()}")
            else:
                print(f"Fetching {repo} into {_hf_cache_dir()} (not in the curated catalog: check its license yourself)")
            code = (
                "import sys; from huggingface_hub import snapshot_download; "
                f"print(snapshot_download({r!r}" + (f", allow_patterns={pats!r}))" if pats else "))")
            )
            result = subprocess.run([str(venv_py), "-c", code], text=True)
            if result.returncode != 0:
                print(f"Download failed (exit {result.returncode})")
                sys.exit(result.returncode)
        hint = f" --speaker-mlx {chosen['default_voice']}" if chosen and chosen["default_voice"] else ""
        print(f'Done. Try it: claude-tts speak --voice-mlx {model_id}{hint} "hello there"')
        return

    print(f"Unknown mlx subcommand: {sub}")
    print("Available: status, list-available, pull")
    sys.exit(2)


def _sherpa_install(model_id: str, *, assume_yes: bool = False) -> int:
    """Download, verify, and extract a curated sherpa model.

    Returns 0 on success, non-zero on any failure or user abort. Idempotent:
    if the target directory already has a recognized layout, reports and
    exits without re-downloading.
    """
    from claude_code_tts.sherpa_catalog import get_entry

    entry = get_entry(model_id)
    if entry is None:
        print(f"Unknown model id: {model_id}")
        print("Run `claude-tts sherpa list-available` to see the curated picks.")
        return 2

    target_dir = SHERPA_MODELS_DIR / model_id
    if target_dir.is_dir() and _detect_sherpa_layout(target_dir) != "incomplete":
        print(f"Model already installed at {target_dir}")
        print(f"(layout: {_detect_sherpa_layout(target_dir)})")
        print()
        print("Test it:")
        print(f'  claude-tts speak --voice-sherpa {model_id} "hello there"')
        return 0

    # Show plan + confirm
    print(f"Model: {entry['id']}")
    print(f"Layout: {entry['layout']} ({entry['voices']} voices, {entry['language']})")
    print(f"License: {entry['license_weights']} (weights)")
    print("License notes:")
    # Wrap the long notes string at ~70 cols for readability
    notes = entry['license_notes']
    line = ""
    for word in notes.split():
        if len(line) + len(word) + 1 > 68:
            print(f"  {line}")
            line = word
        else:
            line = f"{line} {word}" if line else word
    if line:
        print(f"  {line}")
    print()
    print(f"Download: {entry['compressed_bytes'] // (1024*1024)} MB → ~{entry['extracted_mb']} MB extracted")
    print(f"URL: {entry['url']}")
    print(f"SHA256 (expected): {entry['sha256']}")
    print(f"Install to: {target_dir}")
    print()

    if not assume_yes:
        try:
            ans = input("Proceed? [Y/n] ").strip().lower()
        except EOFError:
            ans = ""
        if ans and ans not in ("y", "yes"):
            print("Aborted by user. No changes made.")
            return 0

    # Download
    archive = SHERPA_MODELS_DIR / ".tmp" / f"{model_id}.tar.bz2"
    archive.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {entry['url']} ...")
    if not _download_with_progress(
        entry["url"], archive, entry["compressed_bytes"]
    ):
        return 3

    # Verify
    print("Verifying SHA256 ...", end=" ", flush=True)
    digest = _sha256_file(archive)
    if digest != entry["sha256"]:
        print("MISMATCH")
        print(f"  Expected: {entry['sha256']}")
        print(f"  Got:      {digest}")
        archive.unlink(missing_ok=True)
        return 4
    print("OK")

    # Extract
    print(f"Extracting to {SHERPA_MODELS_DIR} ...")
    extracted = _extract_tarbz2(archive, SHERPA_MODELS_DIR)
    archive.unlink(missing_ok=True)
    if extracted is None:
        return 5

    # If the archive's top-level dir name doesn't match our id, rename.
    if extracted != target_dir:
        if target_dir.exists():
            shutil.rmtree(target_dir)
        extracted.rename(target_dir)

    # Verify the layout
    layout = _detect_sherpa_layout(target_dir)
    if layout == "incomplete":
        print(f"Warning: extracted directory has unrecognized layout. "
              f"Files present: {sorted(p.name for p in target_dir.iterdir())}")
        return 6

    # Cleanup tmp dir if empty
    tmp = SHERPA_MODELS_DIR / ".tmp"
    if tmp.is_dir() and not any(tmp.iterdir()):
        tmp.rmdir()

    print()
    print(f"Installed: {target_dir} (layout: {layout})")
    print()
    print("Test it:")
    print(f'  claude-tts speak --voice-sherpa {model_id} "hello there, this is a test"')
    print()
    print("Configure as a persona — add to ~/.claude-tts/config.json:")
    print('  "personas": {')
    print(f'    "claude-{model_id}": {{')
    print(f'      "voice_sherpa": "{model_id}",')
    print('      "speaker_sherpa": 0,')
    print('      "speed": 1.0')
    print('    }')
    print('  }')
    return 0


def cmd_mode(args: argparse.Namespace) -> None:
    """Show or set TTS mode."""
    config = load_raw_config()

    if not args.value:
        mode = config.get("mode", "direct")
        print(f"Mode: {mode}")
        print("")
        print("Usage: /tts-mode direct|queue")
        return

    config["mode"] = args.value
    save_raw_config(config)
    print(f"Mode set to: {args.value}")


def cmd_pause(args: argparse.Namespace) -> None:
    """Toggle the pause hold, the way the hotkey does.

    Only the flag is written, through the daemon's own setter. The play loop polls it
    every 50 ms and stops the player itself, treating the stop as a pause (position
    saved, replay on resume). Killing the player from here instead, as this command did
    through 9.33.0, made the daemon see a finished process and drop the message.

    Under a person's hold, while a click on a page plays through it, the toggle stops that
    read and leaves the hold in place: releasing everyone to silence one read was the
    wrong way round (JMO, D112 B). The next press releases as before.
    """
    from claude_code_tts.state import (
        click_read_through_hold,
        pause_source,
        read_playback_state,
        set_paused,
        stop_read,
    )

    state = read_playback_state()
    read = click_read_through_hold(state)
    if read:
        stop_read(read)
        _notify("Read stopped, still held")
        print("Stopped the read that played through the hold; still held")
    elif state.get("paused", False) and state.get("paused_by") == "user" and state.get("let_through"):
        # A focus hold is not a pause to toggle off: through 9.82.1 a press here released it and
        # every room played while JMO talked to two friends (Haley, 2026-10-28, twice). The
        # hold stays; the release is the kraken's, said by name.
        rooms = ", ".join(str(r) for r in state["let_through"])
        _notify("A hold is set; claude-tts kraken releases it")
        print(
            f"A hold is set, letting {rooms} through; nothing changed. "
            "claude-tts kraken releases everyone, claude-tts hold --clear holds everyone.",
            file=sys.stderr,
        )
        sys.exit(1)
    elif state.get("paused", False):
        set_paused(False)
        from claude_code_tts.meeting import describe as describe_meeting

        meeting = describe_meeting(state.get("meeting"))
        _notify("Playback resumed, after the meeting" if meeting else "Playback resumed")
        print(f"Resumed; the meeting still holds every voice ({meeting})" if meeting else "Resumed")
    else:
        set_paused(True, "user", pause_source("claude-tts pause"))
        _notify("Playback paused")
        print("Paused")


def cmd_hold(args: argparse.Namespace) -> None:
    """Hold everyone; let the named rooms (and this session, with --me) speak on.

    Bare `hold` holds everyone when nobody holds them. Over a person's hold already in place
    it changes nothing and prints that hold, so it is safe as a question: through 9.51.2 it
    cleared the list, and a person asking "who is held" undid a --let from two days before.
    `--let` and `--me` add to the list, so a person can let one friend through, then a
    second; `--clear` empties the list first, and with `--let` leaves only the rooms named.
    The rooms not on the list queue behind the scenes until `claude-tts kraken`.
    """
    from claude_code_tts.state import hold, let_rooms, pause_source, read_playback_state, room_tag

    rooms = list(args.let or [])
    if args.me:
        rooms.append(get_session_id(for_write=True))
    before = read_playback_state()
    held_by_person = bool(before.get("paused") and before.get("paused_by") == "user")
    if args.clear:
        state = hold(rooms, pause_source("claude-tts hold --clear"))
    elif rooms:
        state = let_rooms(rooms, pause_source("claude-tts hold --let"))
    elif held_by_person:
        state = before
    else:
        state = hold([], pause_source("claude-tts hold"))
    letting = state.get("let_through") or []
    names = ", ".join(room_tag(r) if r == get_session_id(for_write=True) else r for r in letting)
    if state is before:
        print(f"Already held, nothing changed. Letting through: {names or 'nobody'}")
        print("claude-tts hold --let <room> adds one, --clear empties the list, claude-tts kraken releases")
    elif letting:
        print(f"Held. Letting through: {names}")
    else:
        print("Held. Nobody is let through; claude-tts hold --let <room> or claude-tts kraken")
    was = list(before.get("let_through") or []) if held_by_person else None
    dropped = [r for r in (was or []) if r not in letting]
    if dropped:
        print(f"No longer let through: {', '.join(dropped)}")
    if rooms:
        # A room let through is heard: its voice switch goes on too (roomvoice.py, 9.98.0).
        from claude_code_tts.roomvoice import NotApplied, voice_on_for

        try:
            turned = voice_on_for(rooms)
        except NotApplied as e:
            _voice_not_applied(e.outcome)
            return
        if turned:
            print(f"Voice turned on (let through, it was muted): {', '.join(turned)}")
    if state.get("mic_held"):
        print("A recording is in progress; the rooms let through wait for it to end")


RENDER_DEFAULT_WAIT_S = 120.0
RENDER_MAX_BYTES = 1_000_000  # a write-up, not a book: about 25 minutes of speech at 1.0


def cmd_render(args: argparse.Namespace) -> None:
    """This room's words from a file as an audio clip the daemon makes and never plays (render.py).

    Prints the clip's path and exits 0 once it is made; 1 when it failed, was dropped, the
    daemon is not running or the wait ran out (the job stays queued); 2 for usage. `--done ID`
    deletes a used clip: 0 deleted, 1 nothing there.
    """
    from claude_code_tts import ledger, render
    from claude_code_tts.audio import daemon_healthy, queue_message_fields
    from claude_code_tts.filter import filter_text

    session_id = get_session_id(for_write=True)
    if args.done:
        if not render.valid_id(args.done):
            print(f"Not a render id: {args.done!r} (letters, digits, . _ -; 1-128)", file=sys.stderr)
            sys.exit(2)
        gone = render.done(session_id, args.done)
        if not gone:
            print(f"No clip {args.done} for {session_id}", file=sys.stderr)
            sys.exit(1)
        print(f"Deleted {', '.join(p.name for p in gone)}")
        return
    if not args.from_file or not args.id:
        print("Usage: claude-tts render --from-file PATH --id ID [--wait N], or --done ID", file=sys.stderr)
        sys.exit(2)
    if not render.valid_id(args.id):
        print(f"Not a render id: {args.id!r} (letters, digits, . _ -; 1-128, no leading dot)", file=sys.stderr)
        sys.exit(2)
    src = Path(args.from_file).expanduser()
    try:
        if src.stat().st_size > RENDER_MAX_BYTES:
            print(f"{src} is over {RENDER_MAX_BYTES} bytes; render a shorter text", file=sys.stderr)
            sys.exit(2)
        raw = src.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        print(f"Cannot read {src}: {e}", file=sys.stderr)
        sys.exit(2)
    text = filter_text(raw)
    if not text.strip():
        print(f"Nothing to say: {src} has no speakable text after the filter", file=sys.stderr)
        sys.exit(1)
    if not daemon_healthy():
        print("The daemon is not running, so nothing renders: claude-tts daemon start, then render again",
              file=sys.stderr)
        sys.exit(1)
    cfg = load_config(session_id)
    ledger_id = ledger.new_id()
    if not ledger.record(session_id, {"id": ledger_id, "event": "render", "render_id": args.id,
                                      "project": cfg.project_name, "text": raw, "spoken_chars": len(text)}):
        print("Voice ledger write failed; rendering anyway", file=sys.stderr)
    job = {**queue_message_fields(text, cfg), "id": args.id, "ledger_id": ledger_id, "timestamp": time.time()}
    render.write_job(job)
    if args.wait <= 0:
        print(f"Render {args.id} queued for {session_id}; exit 1 until it is made (--wait 0)", file=sys.stderr)
        sys.exit(1)
    deadline = time.monotonic() + args.wait
    while time.monotonic() < deadline:
        hit = next((o for o in reversed(ledger.outcomes(session_id)) if o.get("id") == ledger_id), None)
        if hit is not None and hit.get("outcome") in (render.OUTCOME_RENDERED, "failed", "dropped"):
            if hit["outcome"] == render.OUTCOME_RENDERED:
                # The daemon's path is its HOME's; ~/.claude-tts is the same directory here.
                clip = next((p for p in render.clip_paths(session_id, args.id)[:-1] if p.exists()), None)
                print(clip or hit.get("path", ""))
                sys.exit(0 if clip else 1)
            reason = f" ({hit['reason']})" if hit.get("reason") else ""
            print(f"Render {args.id}: {hit['outcome']}{reason}", file=sys.stderr)
            sys.exit(1)
        time.sleep(0.25)
    print(f"Render {args.id}: not made after {args.wait:.0f}s; it stays queued", file=sys.stderr)
    sys.exit(1)


SUMMON_SOURCE = "summon"
SUMMON_DEFAULT_VOLUME = 80
SUMMON_DEFAULT_WAIT_S = 120.0
_SETTLED = ("played", "failed", "cancelled", "dropped")


def cmd_summon(args: argparse.Namespace) -> None:
    """Call the person: this room's words next, through their hold, louder, and say if it landed.

    One now block in this room's voice. It plays through a person's hold or pause set before it,
    the way a click on a page does, and lets no other room through; the hold stays as it was. It
    plays even if this session is muted, and leaves the mute as it was. It waits for a recording
    (the person is speaking) and never plays during a call. While it plays the daemon raises the
    Mac's output volume to at least --volume and unmutes it, then puts both back. The words go
    into this room's voice ledger first; the command waits for the daemon's outcome and exits 0
    only when it played. It goes next, after the message playing now (a let-through room's) ends.
    """
    from claude_code_tts import ledger
    from claude_code_tts.audio import daemon_healthy, write_queue_message
    from claude_code_tts.state import in_meeting, read_playback_state, summon_allowed

    text = " ".join(args.text).strip()
    if not text:
        print("Nothing to say: claude-tts summon 'JMO I need your help!'", file=sys.stderr)
        sys.exit(2)
    if not 1 <= args.volume <= 100:
        print(f"--volume must be 1-100, not {args.volume}", file=sys.stderr)
        sys.exit(2)
    session_id = get_session_id(for_write=True)
    if not summon_allowed(session_id, load_raw_config().get("summon_from")):
        # The daemon drops it too; refusing here says so at once and queues nothing.
        print(f"Summon refused: config summon_from does not list {session_id}", file=sys.stderr)
        sys.exit(1)
    if not daemon_healthy():
        print("The daemon is not running, so nobody heard it: claude-tts daemon start, then summon again",
              file=sys.stderr)
        sys.exit(1)
    cfg = load_config(session_id)
    msg_id = ledger.new_id()
    cfg.message_id = msg_id
    entry = {"id": msg_id, "event": "summon", "project": cfg.project_name, "text": text, "volume": args.volume}
    extra = {"lane": "now", "source": SUMMON_SOURCE, "summon": True, "volume": args.volume}
    # Without --sound the playing machine's config summon_sound decides (summonsound.py).
    sound = getattr(args, "sound", None)
    if sound:
        entry["sound"] = extra["summon_sound"] = sound
    if not ledger.record(session_id, entry):
        print("Voice ledger write failed; summoning anyway", file=sys.stderr)
    write_queue_message(text, cfg, extra=extra)
    print(f"Summon {msg_id} queued for {session_id}, output volume at least {args.volume}")
    if getattr(args, "no_wait", False):
        # The caller's job ends at the queue (a hub's tap, 9.96.0): queued is success for it.
        # The daemon writes the outcome to the room's ledger as for any summon.
        sys.exit(0)
    if args.wait <= 0:
        # Queued is not heard: exit 0 means it played, and nobody waited to learn that.
        print(f"Summon {msg_id}: queued, not waited for (--wait 0); exit 1 until an outcome says played",
              file=sys.stderr)
        sys.exit(1)

    deadline = time.monotonic() + args.wait
    said_why = ""
    while time.monotonic() < deadline:
        hit = next((o for o in reversed(ledger.outcomes(session_id)) if o.get("id") == msg_id), None)
        if hit is not None and hit.get("outcome") in _SETTLED:
            outcome = str(hit["outcome"])
            reason = f" ({hit['reason']})" if hit.get("reason") else ""
            print(f"Summon {msg_id}: {outcome}{reason}", file=sys.stdout if outcome == "played" else sys.stderr)
            sys.exit(0 if outcome == "played" else 1)
        state = read_playback_state()
        why = (
            "a call holds every voice; it plays when the call ends"
            if in_meeting(state)
            else "a recording is in progress; it plays when the recording ends"
            if state.get("paused_by") == "mic" or state.get("mic_held")
            else ""
        )
        if why and why != said_why:
            print(f"Waiting: {why}")
            said_why = why
        time.sleep(0.25)
    print(
        f"Summon {msg_id}: not spoken after {args.wait:.0f}s; it stays queued. "
        f"claude-tts ledger --last 1 shows its outcome later",
        file=sys.stderr,
    )
    sys.exit(1)


def cmd_kraken(args: argparse.Namespace) -> None:
    """Release the kraken: everyone speaks again, in the order they queued.

    With --drop, what the hold kept is dropped first (a drop-all control the daemon takes at
    the top of its next pass, one `dropped (kraken)` ledger outcome per message), so a long
    hold's speech is not replayed on release. The release waits up to a few seconds for
    a running daemon to take the control; without a daemon the control waits in the queue
    and the next daemon takes it before anything older plays.
    """
    from claude_code_tts import msgqueue
    from claude_code_tts.reel import REEL_SESSION
    from claude_code_tts.state import (
        daemon_release,
        is_daemon_running,
        read_playback_state,
        release,
        release_at_least,
    )

    if getattr(args, "drop", False):
        # A TLDL reel waiting in the queue is the summary of what the drop throws away; it stays.
        speech = [
            m for m in msgqueue.scan() if m.get("type") != "control" and m.get("session_id") != REEL_SESSION
        ]
        ids = [str(m.get("id") or "") for m in speech if m.get("id")]
        running, _pid = is_daemon_running()
        daemon_version = daemon_release()
        if running and not release_at_least(daemon_version, "9.49.0"):
            # An older daemon never takes a control while held (the hold filter hides it) and
            # would replay the queue on release; drop the files here, without ledger outcomes.
            dropped = 0
            for m in speech:
                try:
                    Path(m["_file"]).unlink()
                    dropped += 1
                except OSError:
                    pass
            print(
                f"Dropped {dropped} queued message(s) directly: the daemon is "
                f"{daemon_version or 'of unknown release'}, older than 9.49.0, so no ledger outcomes were written"
            )
        else:
            control = msgqueue.write_drop_all_message(ids)
            taken = False
            if running:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if not control.exists():
                        taken = True
                        break
                    time.sleep(0.05)
            if taken:
                print(f"Dropped {len(ids)} queued message(s)")
            elif running:
                print(f"Asked the daemon to drop {len(ids)} queued message(s); it has not taken the request yet")
            else:
                print(f"Daemon not running; {len(ids)} queued message(s) are dropped when it next starts")
    state = release()
    if getattr(args, "drop", False):
        # The daemon rewrites playback.json as it takes the drop; a write of its own landing
        # on this release would keep the hold, so the release is read back and said again
        # when a person's hold is still there (a mic hold that began meanwhile is left alone).
        for _ in range(3):
            time.sleep(0.3)
            state = read_playback_state()
            if not (state.get("paused") and state.get("paused_by") == "user"):
                break
            state = release()
    print("The kraken is released; everyone speaks" if not state.get("paused") else "Could not release")


def cmd_verify(args: argparse.Namespace) -> None:
    """Hash the installed voices against their pins and look for distrusted CA roots; local only."""
    from claude_code_tts import trust
    from claude_code_tts.config import MLX_VENV_DIR, SHERPA_VENV_DIR
    from claude_code_tts.piper_pins import PIPER_SHA256

    checks = (trust.check_voices(VOICES_DIR, PIPER_SHA256) + trust.check_stores()
              + trust.check_venvs({"sherpa": SHERPA_VENV_DIR, "mlx": MLX_VENV_DIR}))
    if args.json:
        print(json.dumps([c.__dict__ for c in checks], indent=2))
    else:
        for c in sorted(checks, key=lambda c: trust.STATUS_ORDER.index(c.status)):
            if c.status == "ok" and not args.all:
                continue
            print(f"{c.status:<9}{c.what}: {c.detail}")
            if c.fix:
                print(f"{'':9}fix: {c.fix}")
        counts = {s: sum(c.status == s for c in checks) for s in trust.STATUS_ORDER}
        print(", ".join(f"{n} {s}" for s, n in counts.items() if n) + " (nothing was sent anywhere)")
    sys.exit(trust.exit_code(checks))


def cmd_ledger(args: argparse.Namespace) -> None:
    """What a session's hooks were asked to speak, in full, and what the daemon did with each."""
    from claude_code_tts import ledger

    if args.sessions:
        for sid in ledger.sessions():
            print(f"{len(ledger.read(sid)):6d}  {sid}")
        return
    sid = args.session or get_session_id()
    rows = ledger.read(sid, limit=args.last)
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    if not rows:
        print(f"No ledger for {sid} at {ledger.ledger_dir()}")
        return
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(float(r.get("ts") or 0)))
        outcome = str(r.get("outcome") or ("skipped" if r.get("skipped") else "queued"))
        if r.get("outcome_reason"):
            outcome += f" ({r['outcome_reason']})"
        text = " ".join(str(r.get("text", "")).split())
        shown = text if args.full else text[:80]
        print(f"{when}  {str(r.get('event', '?')):<13} {outcome:<22} {len(text):6d} chars  {shown}")


def _notify(text: str) -> None:
    """A desktop notification where one is available; silent elsewhere."""
    if sys.platform == "darwin" and shutil.which("osascript"):
        subprocess.run(
            ["osascript", "-e", f'display notification "{text}" with title "Claude TTS"'],
            capture_output=True,
        )


def cmd_test(args: argparse.Namespace) -> None:
    """Test TTS with a realistic workflow sample."""
    from claude_code_tts.audio import generate_speech, play_audio

    cfg = load_config()

    quick = "Hello! I'm ready to help you with your project today."
    table = (
        "Here's a summary of the changes. The first item is authentication, "
        "which is complete. The second item is database migrations, currently "
        "in progress. The third item is API endpoints, still pending review."
    )
    full = (
        "Alright, I've analyzed the codebase and here's what I found.\n\n"
        "The main issue is in the authentication module. There are three files "
        "we need to update: the user controller, the auth middleware, and the "
        "session handler.\n\n"
        "For the user controller, we need to add input validation before "
        "processing the login request. This prevents injection attacks and "
        "ensures data integrity.\n\n"
        "The auth middleware needs a small fix. Currently it's not properly "
        "checking token expiration, which could allow stale sessions to persist.\n\n"
        "Finally, the session handler should implement the new refresh token "
        "logic we discussed.\n\n"
        "I'll start with the user controller since that's the most critical "
        "security fix. Does this plan sound good to you?"
    )

    if args.quick:
        text = quick
        test_type = "quick"
    elif args.table:
        text = table
        test_type = "table"
    else:
        text = full
        test_type = "full"

    method = cfg.speed_method or "playback"

    print(f"Testing persona: {cfg.active_persona}")
    print(f"  Voice: {cfg.voice}")
    print(f"  Speed: {cfg.speed}x ({method})")
    print("")
    print(f"Playing {test_type} test...")

    wav = generate_speech(
        text,
        voice_path=cfg.voice_path,
        voice_kokoro=cfg.voice_kokoro,
        voice_kokoro_blend=cfg.voice_kokoro_blend,
        speed=cfg.speed,
        speed_method=method,
    )
    if wav:
        play_audio(wav, speed=cfg.speed, speed_method=method, background=False)
    else:
        print(_explain_speech_failure())
        return

    print("")
    print("Test complete. How did that sound?")
    print("")
    print("Adjust settings with:")
    print(f"  /tts-speed <value>     Change speed (current: {cfg.speed}x)")
    print("  /tts-persona <name>    Switch persona")
    print("  /tts-random            Try a random voice")


def _explain_speech_failure() -> str:
    """Turn audio.last_error() into a message a user can act on.

    Issue #1 reported a bare "Failed to generate speech"; the reason had been
    recorded all along, just never shown outside the daemon log.
    """
    from claude_code_tts.audio import last_error

    reason = last_error() or "no backend produced audio"
    lines = ["Failed to generate speech: " + reason.split(" (")[0]]
    if reason.startswith("piper not on PATH"):
        lines.append("  Install Piper:  uv tool install piper-tts   (or: pipx install piper-tts)")
        lines.append("  Then make sure ~/.local/bin is on your PATH, or run: claude-tts-install")
    elif reason.startswith("voice model missing"):
        name = Path(reason.split(": ", 1)[1]).stem if ": " in reason else ""
        lines.append(f"  Download it:    claude-tts-install --voice {name}".rstrip())
    elif reason.startswith("mlx backend not enabled"):
        lines.append("  Enable it:      claude-tts-install --enable-mlx   (Apple silicon only)")
    elif reason.startswith("mlx worker for "):
        model = reason.split("mlx worker for ", 1)[1].split(" ", 1)[0]
        lines.append(f"  Fetch the model first if you have not: claude-tts mlx pull {model}")
        lines.append("  Worker log:     ~/.claude-tts/workers/mlx-worker.log")
    lines.append("  Details:        ~/.claude-tts/debug.log")
    return "\n".join(lines)


def cmd_bridge(args: argparse.Namespace) -> None:
    """Manage the loopback HTTP bridge (browser pages -> daemon)."""
    from claude_code_tts.bridge import TOKEN_FILE, ensure_token, get_http_config, read_token

    sub = getattr(args, "bridge_command", None)
    http = get_http_config()

    if sub == "status":
        print(f"Bridge: {'enabled' if http['enabled'] else 'disabled'}")
        print(f"Listen: http://{http['bind']}:{http['port']}")
        print(f"Token:  {TOKEN_FILE} ({'present' if read_token() else 'not created yet'})")
        origins = http.get("allowed_origins") or []
        print(f"Allowed origins: {', '.join(origins) if origins else '(none; userscripts only)'}")
        if http["enabled"]:
            print("Restart the daemon after changing any of this: claude-tts daemon restart")
    elif sub == "token":
        print(ensure_token())
    elif sub in ("enable", "disable"):
        config = load_raw_config()
        block = {**http, **config.get("http", {})}
        block["enabled"] = sub == "enable"
        port = getattr(args, "port", None)
        if port:
            block["port"] = int(port)
        config["http"] = block
        save_raw_config(config)
        if sub == "enable":
            ensure_token()
            print(f"Bridge enabled on http://{block['bind']}:{block['port']}")
            print(f"Bearer token: {TOKEN_FILE}  (claude-tts bridge token prints it)")
        else:
            print("Bridge disabled")
        print("Restart the daemon to apply: claude-tts daemon restart")
    elif sub == "allow-origin":
        config = load_raw_config()
        block = {**http, **config.get("http", {})}
        origins = list(block.get("allowed_origins", []))
        origin = args.origin.rstrip("/")
        if origin not in origins:
            origins.append(origin)
        block["allowed_origins"] = origins
        config["http"] = block
        save_raw_config(config)
        print(f"Allowed origins: {', '.join(origins)}")
        print("Restart the daemon to apply: claude-tts daemon restart")
    else:
        print("Usage: claude-tts bridge <status|token|enable|disable|allow-origin ORIGIN>")


def cmd_speak(args: argparse.Namespace) -> None:
    """Speak text (standalone tool or from hook)."""
    from claude_code_tts.audio import generate_speech, play_audio

    if args.from_hook:
        _speak_from_hook(args)
        return

    # --from-file mode: read file, filter for speech, speak it
    if args.from_file:
        from claude_code_tts.filter import read_and_filter
        file_path = Path(args.from_file).expanduser()
        try:
            text = read_and_filter(file_path)
        except FileNotFoundError as e:
            print(str(e))
            sys.exit(1)
        if not text:
            print("File produced no speakable content after filtering.")
            sys.exit(0)
        if args.reader:
            original = file_path.read_text(encoding="utf-8", errors="replace")
            _print_reader(original, text)
            if args.preview:
                return
            # Show reader then speak
            print()
            from claude_code_tts.audio import speak
            cfg = load_config()
            words = text.split()
            print(f"Reading {len(words)} words via {'queue' if cfg.mode == 'queue' else 'direct'} mode...")
            speak(text, cfg)
            return
        if args.preview:
            _print_preview(text)
            return
        # Use the queue so we don't stomp on other speech
        from claude_code_tts.audio import speak
        cfg = load_config()
        words = text.split()
        print(f"Reading {len(words)} words via {'queue' if cfg.mode == 'queue' else 'direct'} mode...")
        speak(text, cfg)
        return
    else:
        # Standalone mode: claude-tts speak "text" [--voice V] [--speed S]
        text = args.text
        if not text:
            print("Usage: claude-tts speak \"text to speak\"")
            print("       claude-tts speak --from-file <path> [--preview]")
            print("       claude-tts speak --from-hook --hook-type stop")
            sys.exit(1)

    cfg = load_config()

    # Queue routing: when no CLI overrides given, honour cfg.mode so that
    # `claude-tts speak "text"` called by the VoiceServer (or any automation)
    # serialises through the daemon instead of playing a concurrent direct stream.
    _has_overrides = (
        args.voice
        or args.speed
        or args.speaker is not None
        or getattr(args, "voice_sherpa", None)
        or getattr(args, "voice_mlx", None)
        or getattr(args, "speaker_mlx", "")
        or getattr(args, "lang_mlx", "")
        or getattr(args, "random", False)
    )
    if cfg.mode == "queue" and not _has_overrides:
        from claude_code_tts.audio import daemon_healthy
        from claude_code_tts.audio import speak as _queue_speak
        if daemon_healthy():
            _queue_speak(text, cfg)
            return

    voice_path: Path | None = cfg.voice_path
    voice_kokoro = cfg.voice_kokoro
    voice_kokoro_blend = cfg.voice_kokoro_blend
    voice_sherpa = cfg.voice_sherpa
    speaker_sherpa = cfg.speaker_sherpa
    voice_mlx = cfg.voice_mlx
    speaker_mlx = cfg.speaker_mlx
    lang_mlx = cfg.lang_mlx
    speed = cfg.speed
    speed_method = cfg.speed_method or "playback"
    speaker = cfg.speaker_piper if cfg.speaker_piper >= 0 else None

    # CLI overrides for mlx take precedence and disable other backends for
    # this one-shot call; a catalog id resolves to its Hugging Face repo.
    if getattr(args, "voice_mlx", None):
        from claude_code_tts.mlx_catalog import CATALOG, default_lang_for, resolve_model
        catalog = CATALOG.get(args.voice_mlx)
        voice_mlx = resolve_model(args.voice_mlx)
        speaker_mlx = getattr(args, "speaker_mlx", "") or (catalog["default_voice"] if catalog else "")
        lang_mlx = getattr(args, "lang_mlx", "") or default_lang_for(args.voice_mlx, speaker_mlx)
        voice_sherpa = ""
        voice_kokoro = ""
        voice_kokoro_blend = ""
        voice_path = None
    elif voice_mlx and (getattr(args, "speaker_mlx", "") or getattr(args, "lang_mlx", "")):
        # The persona is already on mlx: the voice and language flags apply to this call.
        from claude_code_tts.mlx_catalog import default_lang_for
        if getattr(args, "speaker_mlx", ""):
            speaker_mlx = args.speaker_mlx
            lang_mlx = getattr(args, "lang_mlx", "") or default_lang_for(voice_mlx, speaker_mlx)
        else:
            lang_mlx = args.lang_mlx

    # CLI overrides for sherpa take precedence and disable other backends
    # for this one-shot call.
    if getattr(args, "voice_sherpa", None):
        voice_sherpa = args.voice_sherpa
        speaker_sherpa = getattr(args, "speaker_sherpa", -1)
        voice_kokoro = ""
        voice_kokoro_blend = ""
        voice_mlx = ""
        voice_path = None

    if args.voice:
        voice_path = VOICES_DIR / f"{args.voice}.onnx"
        speaker = None  # the persona's speaker id names a voice in its own model, not this one
        voice_kokoro = ""
        voice_kokoro_blend = ""
        voice_sherpa = ""
        voice_mlx = ""
    if args.speed:
        speed = args.speed
    if args.speaker is not None:
        speaker = args.speaker
    # An mlx voice chosen on the command line goes through the daemon in queue
    # mode: its worker already holds the model, where a one-shot process would
    # load it again for every call and throw it away.
    mlx_chosen = bool(getattr(args, "voice_mlx", None)) or bool(
        voice_mlx and (getattr(args, "speaker_mlx", "") or getattr(args, "lang_mlx", ""))
    )
    if mlx_chosen and not args.voice and not getattr(args, "voice_sherpa", None) and cfg.mode == "queue":
        from dataclasses import replace

        from claude_code_tts.audio import daemon_healthy, write_queue_message
        if daemon_healthy():
            queued = replace(
                cfg, voice_mlx=voice_mlx, speaker_mlx=speaker_mlx, lang_mlx=lang_mlx,
                voice_kokoro="", voice_kokoro_blend="", voice_sherpa="", speed=speed, speed_method=speed_method,
            )
            write_queue_message(text, queued, engine="mlx")
            print(f"Voice: mlx/{voice_mlx}" + (f" {speaker_mlx}" if speaker_mlx else "") + (f" lang {lang_mlx}" if lang_mlx else ""))
            print(f"Speed: {speed}x ({speed_method})")
            print("Queued to the daemon, whose mlx worker keeps the model loaded.")
            return

    if getattr(args, "random", False) and voice_path is not None:
        # Random speaker from multi-speaker model
        voice_json = voice_path.with_suffix(".onnx.json")
        if voice_json.exists():
            try:
                meta = json.loads(voice_json.read_text())
                num_speakers = meta.get("num_speakers", 1)
                if num_speakers > 1:
                    speaker = random.randint(0, num_speakers - 1)
                    print(f"Random speaker: {speaker}/{num_speakers}")
            except (json.JSONDecodeError, OSError):
                pass

    if voice_mlx:
        print(f"Voice: mlx/{voice_mlx}" + (f" {speaker_mlx}" if speaker_mlx else "") + (f" lang {lang_mlx}" if lang_mlx else ""))
    elif voice_sherpa:
        print(f"Voice: sherpa/{voice_sherpa}")
        if speaker_sherpa >= 0:
            print(f"Speaker: {speaker_sherpa}")
    else:
        print(f"Voice: {voice_path.stem if voice_path else 'kokoro'}")
        if speaker is not None:
            print(f"Speaker: {speaker}")
    print(f"Speed: {speed}x ({speed_method})")
    print()

    wav = generate_speech(
        text,
        voice_path=voice_path if voice_path and voice_path.exists() else None,
        voice_kokoro=voice_kokoro,
        voice_kokoro_blend=voice_kokoro_blend,
        voice_sherpa=voice_sherpa,
        speaker_sherpa=speaker_sherpa,
        voice_mlx=voice_mlx,
        speaker_mlx=speaker_mlx,
        lang_mlx=lang_mlx,
        speed=speed,
        speed_method=speed_method,
        speaker=speaker,
    )
    if wav:
        play_audio(wav, speed=speed, speed_method=speed_method, background=False)
    else:
        print(_explain_speech_failure())
        sys.exit(1)


def _print_preview(text: str) -> None:
    """Print a word-wrapped preview of what would be spoken."""
    print("--- Preview (what would be spoken) ---")
    print()
    words = text.split()
    line = ""
    for word in words:
        if len(line) + len(word) + 1 > 80:
            print(line)
            line = word
        else:
            line = f"{line} {word}" if line else word
    if line:
        print(line)
    print()
    print(f"--- {len(words)} words, ~{len(words) // 150 + 1} min at 2x ---")


def _print_reader(original: str, filtered: str) -> None:
    """Print side-by-side view: original (left) | filtered (right).

    Gives you the visual follow-along while the voice reads the filtered version.
    If something in the filtered text doesn't make sense, glance left for context.

    Aligns by paragraph so related content stays roughly at the same vertical
    position on both sides.
    """
    try:
        term_width = os.get_terminal_size().columns
    except OSError:
        term_width = 120

    # Each side gets half the width minus the divider
    col_width = (term_width - 3) // 2  # 3 for " | " divider
    if col_width < 20:
        # Terminal too narrow for side-by-side, fall back to sequential
        print("=== Original ===")
        print(original)
        print()
        print("=== Filtered (what will be spoken) ===")
        print(filtered)
        return

    import textwrap

    def wrap_paragraph(text: str, width: int) -> list[str]:
        """Wrap a paragraph into lines, preserving blank lines as separators."""
        if not text.strip():
            return [""]
        return textwrap.wrap(text, width=width) or [""]

    # Split both sides into paragraphs (blank-line separated)
    left_paras = re.split(r"\n\n+", original)
    right_paras = re.split(r"\n\n+", filtered) if filtered.strip() else [""]

    # Print header
    header_l = "ORIGINAL".center(col_width)
    header_r = "SPOKEN".center(col_width)
    print(f"{header_l} | {header_r}")
    print(f"{'-' * col_width}-+-{'-' * col_width}")

    # Walk through paragraphs, aligning them vertically
    # Each original paragraph gets paired with the next available spoken paragraph
    ri = 0  # right paragraph index
    for left_para in left_paras:
        # Wrap the left paragraph into lines
        left_lines: list[str] = []
        for line in left_para.split("\n"):
            if not line.strip():
                left_lines.append("")
            else:
                left_lines.extend(textwrap.wrap(line, width=col_width) or [""])

        # Get the matching right paragraph (if any remain)
        right_lines: list[str] = []
        if ri < len(right_paras):
            right_lines = wrap_paragraph(right_paras[ri], col_width)
            ri += 1

        # Pad to equal height
        height = max(len(left_lines), len(right_lines))
        left_lines.extend([""] * (height - len(left_lines)))
        right_lines.extend([""] * (height - len(right_lines)))

        for left, right in zip(left_lines, right_lines, strict=False):
            print(f"{left:<{col_width}} | {right:<{col_width}}")

        # Separator between paragraph groups
        print(f"{'':<{col_width}} | {'':<{col_width}}")

    # Print any remaining right paragraphs
    while ri < len(right_paras):
        right_lines = wrap_paragraph(right_paras[ri], col_width)
        ri += 1
        for right in right_lines:
            print(f"{'':<{col_width}} | {right:<{col_width}}")
        print(f"{'':<{col_width}} | {'':<{col_width}}")


def extract_pai_summary(text: str) -> str | None:
    """Return the spoken summary from a PAI-formatted response, or None.

    PAI responses end with a line like:
        🗣️ Lode: Eight-to-sixteen word summary of what happened.
        🗣️ Summary with no label prefix.

    When multiple 🗣️ lines are present the last one wins.
    Returns None if no such line exists or the summary is empty/whitespace.
    Only the stop hook calls this; post_tool_use is left untouched.
    """
    # U+1F5E3 speaking-head, optional U+FE0F variation selector (VS16), then
    # optional "Label:" prefix (no colon in the label itself), then summary.
    # Cannot use a raw string for the emoji — raw strings don't process \U escapes.
    _head = "\U0001F5E3️?"
    pattern = re.compile(
        r"^\s*" + _head + r"\s*(?:[^:\n]+:\s*)?(.+)$",
        re.MULTILINE,
    )
    matches = pattern.findall(text)
    if not matches:
        return None
    summary = matches[-1].strip()
    return summary if summary else None


def _inherit_session_settings(session_id: str, transcript_path: str) -> bool:
    """First sight of a session named by CLAUDE_TTS_SESSION: copy what its directory already chose.

    Sessions were keyed by Claude Code's project folder until the claude-house kit started exporting
    the sandbox name (2026-09-30). The persona, speed and mute a room had picked stayed under the old
    key, so every rebuilt room came up as claude-prime and JMO had to set each one again. When the
    new key has no session file yet, the directory-keyed session file is copied to it, and a
    `project_personas` pin for that directory becomes the session's persona. Runs once per new key,
    and never touches an existing session file. Returns True when something was inherited.
    """
    if session_file(session_id).exists():
        return False
    m = re.search(r"/projects/([^/]+)/", transcript_path)
    if not m or m.group(1) == session_id:
        return False
    project_id = m.group(1)
    inherited = dict(session_read(project_id))
    if "persona" not in inherited:
        pin = load_raw_config().get("project_personas", {}).get(project_id)
        if pin:
            inherited["persona"] = pin
    from claude_code_tts import mutes

    has_mute = mutes.entry(project_id) is not None
    if not inherited and not has_mute:
        return False
    if inherited:
        atomic_write_json(session_file(session_id), inherited)
    if has_mute:
        # The mute lives in mutes.d (9.100.0): copied by the authority, never waited for here, so
        # a hook does not stall; away from the daemon it is applied before the daemon's next play.
        op = {"op": "inherit", "session": session_id, "from": project_id}
        try:
            if mutes.on_daemon_host():
                mutes.apply(op)
            else:
                mutes.queue(op)
        except (OSError, ValueError) as e:
            debug(f"session {session_id}: mute not inherited from {project_id}: {e}")
    debug(f"session {session_id}: inherited {', '.join(sorted(inherited)) or 'its mute'} from {project_id}")
    return True


# Prompts Claude Code starts in the person's place, which UserPromptSubmit fires for all the
# same: a plugin's message, a background task's "<task-notification>...", another session's
# "Another Claude session sent a message:", an SDK caller's. 2026-10-02: a mail plugin poked
# two rooms every twenty minutes through a morning of meetings and each poke dropped that room's
# unheard replies as "stale"; 32 went in one resume.
#
# The hook input has no origin field, but it has prompt_id, and the transcript's record of the
# prompt (promptId) says who sent it: origin.kind "human" (promptSource "typed" or "queued") is
# the person; "plugin", "peer", "task-notification", or no origin with promptSource "sdk", is
# not. The text was the tell until 2026-11-08, when a capture showed the hook's prompt for a
# plugin message is the plugin's own words: "The <name> plugin sent a message:" is only how the
# transcript shows it, so PLUGIN_PROMPT never matched one, and every mail plugin poke dropped the
# reply of the turn it followed by 0.1 s (two in one room that day, both wanted). The text
# stays as the fallback for a prompt whose record is not found.
PLUGIN_PROMPT = re.compile(r"^\s*(The \S+ plugin sent a message:|<task-notification>|Another Claude session sent a message:)")
# How far back from the end of the transcript the prompt's record is looked for: it is the last
# or nearly the last record when the hook runs; a long tool output after it is not possible yet.
PROMPT_RECORD_TAIL_BYTES = 1 << 20
# What _prompt_sender returns for a prompt the person sent: the origin kind, or the promptSource
# of a record with no origin.
PERSON_SENDERS = frozenset({"human", "typed", "queued"})


def _prompt_sender(transcript_path: object, prompt_id: object) -> str | None:
    """Who sent the prompt, from its transcript record: origin.kind, else promptSource, else "".

    None when there is no record to read (no id, no file, not in the tail, unparsable); "" when
    the record names neither, as one from a Claude Code before origin did. Reads only the tail.
    """
    if not isinstance(transcript_path, str) or not transcript_path or not isinstance(prompt_id, str):
        return None
    if not re.fullmatch(r"[0-9A-Za-z-]{8,64}", prompt_id):
        return None
    needle = f'"promptId":"{prompt_id}"'.encode()
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - PROMPT_RECORD_TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return None
    # The first record with the id is the prompt's own; its turn's tool results carry it after.
    for line in tail.splitlines():
        if needle not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "user" or rec.get("promptId") != prompt_id:
            continue
        origin = rec.get("origin")
        kind = origin.get("kind") if isinstance(origin, dict) else None
        if isinstance(kind, str) and kind:
            return kind
        source = rec.get("promptSource")
        return source if isinstance(source, str) else ""
    return None


def _supersede_from_hook(hook_data: dict, cutoff: float | None = None, wait_s: float = 0.0) -> Path | None:
    """UserPromptSubmit: tell the daemon this session's queued speech is stale; the file written.

    A reply or narration still waiting in a deep queue when the next prompt is typed is
    heard after the person moved on, which costs more than silence. The daemon drops the
    room's messages written before this one (msgqueue.supersede); the one playing finishes.
    Only the person's prompt counts: its transcript record names the sender (_prompt_sender), and
    a plugin, a peer session, a task or an SDK caller means nobody moved on; with no record to
    read, the wording (PLUGIN_PROMPT) is the tell. The record is written after the hook returns,
    so the hook defers to a detached run (_defer_supersede) that calls this again with the
    hook's time as cutoff and wait_s to wait for it.
    Same session as the Stop hook derives, from CLAUDE_TTS_SESSION or the transcript path.
    Only in queue mode with a live daemon, where the hook would queue its speech too.
    Never prints: this hook's stdout reaches Claude's context.
    """
    from claude_code_tts import msgqueue
    from claude_code_tts.audio import daemon_healthy

    if os.environ.get("CLAUDE_TTS_ENABLED", "1") != "1":
        return None
    prompt = hook_data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        debug("user_prompt_submit: no prompt in the input, no supersede")
        return None
    session_id = os.environ.get("CLAUDE_TTS_SESSION", "")
    if not session_id:
        m = re.search(r"/projects/([^/]+)/", str(hook_data.get("transcript_path") or ""))
        session_id = m.group(1) if m else ""
    if not session_id:
        debug("user_prompt_submit: no session, no supersede")
        return None
    cfg = load_config(session_id)
    if cfg.mode != "queue" or not daemon_healthy():
        return None
    when = cutoff if cutoff is not None else time.time()
    transcript_path, prompt_id = hook_data.get("transcript_path"), hook_data.get("prompt_id")
    sender = _await_prompt_sender(transcript_path, prompt_id, wait_s)
    if sender is None and wait_s <= 0 and _prompt_record_expected(transcript_path, prompt_id):
        # Claude Code writes the prompt's record after its UserPromptSubmit hooks return
        # (0.8 s after this hook began, measured 2026-11-08), so the hook cannot read it.
        _defer_supersede(hook_data, when)
        return None
    if sender and sender not in PERSON_SENDERS:
        debug(f"user_prompt_submit: sent by {sender}, not the person; no supersede")
        return None
    if not sender and PLUGIN_PROMPT.match(prompt):
        debug("user_prompt_submit: a plugin sent the prompt, not the person; no supersede")
        return None
    claude_session = hook_data.get("session_id")
    queue_file = msgqueue.write_supersede_message(
        session_id, cfg.project_name, claude_session if isinstance(claude_session, str) else "", cutoff=when
    )
    debug(f"user_prompt_submit: supersede for {session_id} written: {queue_file}")
    return queue_file


# How long the deferred decision waits for the prompt's record before the wording decides, and
# how often it looks. The record landed 0.8 s after the hook began on 2026-11-08.
PROMPT_RECORD_WAIT_S = 5.0
PROMPT_RECORD_POLL_S = 0.05


def _prompt_record_expected(transcript_path: object, prompt_id: object) -> bool:
    """True when a record is worth waiting for: a usable prompt id and a transcript that exists."""
    return (
        isinstance(prompt_id, str)
        and re.fullmatch(r"[0-9A-Za-z-]{8,64}", prompt_id) is not None
        and isinstance(transcript_path, str)
        and bool(transcript_path)
        and os.path.isfile(transcript_path)
    )


def _await_prompt_sender(transcript_path: object, prompt_id: object, wait_s: float) -> str | None:
    """_prompt_sender, asked again every PROMPT_RECORD_POLL_S until it answers or wait_s has passed."""
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        sender = _prompt_sender(transcript_path, prompt_id)
        if sender is not None or time.monotonic() >= deadline:
            return sender
        time.sleep(PROMPT_RECORD_POLL_S)


def _defer_supersede(hook_data: dict, cutoff: float) -> None:
    """Hand the decision to a detached `claude-tts supersede --deferred` and return at once.

    The child reads {"hook": ..., "cutoff": ...} on stdin, waits for the prompt's record, and
    writes the supersede with the hook's own time as its cutoff, so a reply of the new turn
    queued meanwhile is not taken for an old one. Its own session, and no stdout or stderr: the
    hook's pipe must close when the hook exits, or Claude Code waits on it. The cost: a reply the
    person moved past can start playing in the second before the control lands.
    """
    payload = json.dumps({"hook": hook_data, "cutoff": cutoff})
    child = subprocess.Popen(
        [sys.executable, "-m", "claude_code_tts.cli", "supersede", "--deferred"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    assert child.stdin is not None
    child.stdin.write(payload.encode())
    child.stdin.close()
    debug(f"user_prompt_submit: the prompt's record is not written yet; pid {child.pid} decides")


def cmd_supersede(args: argparse.Namespace) -> None:
    """`claude-tts supersede --from-hook`: what hooks/prompt-submitted.sh runs on UserPromptSubmit.

    Reads the hook's JSON from stdin and writes a supersede control for its session, or hands
    that to a detached `--deferred` run that waits for the prompt's transcript record. Prints
    nothing and always exits 0, whatever goes wrong: a UserPromptSubmit hook's stdout is
    added to the prompt, and a failing one must never get in the way of the prompt.
    """
    if not (args.from_hook or args.deferred):
        return
    try:
        data = json.loads(sys.stdin.read() or "{}")
        if not isinstance(data, dict):
            return
        if args.deferred:
            hook, cutoff = data.get("hook"), data.get("cutoff")
            if isinstance(hook, dict) and isinstance(cutoff, (int, float)):
                _supersede_from_hook(hook, cutoff=float(cutoff), wait_s=PROMPT_RECORD_WAIT_S)
        else:
            claude_session = data.get("session_id")
            if isinstance(claude_session, str):
                # So `claude-tts name --here` works from a session's first turn (2 ms of ps).
                from claude_code_tts.session import pin_claude_session

                pin_claude_session(claude_session)
            _supersede_from_hook(data)
    except Exception as e:  # noqa: BLE001
        debug(f"user_prompt_submit: supersede failed: {e}")


def _ledger_record(
    session_id: str, cfg: Any, hook_type: str, transcript_path: str, line: int, text: str, **extra: object
) -> str:
    """One line in the room's voice ledger for the text this hook accepted, before the filter.

    Mints the id the queue message will carry (cfg.message_id), so the daemon's outcome line
    joins back to these words. A failed write is one debug line; speech goes on without it.
    """
    from claude_code_tts import ledger

    msg_id = ledger.new_id()
    cfg.message_id = msg_id
    entry: dict = {
        "id": msg_id,
        "event": hook_type,
        "claude_session": cfg.claude_session_id,
        "project": cfg.project_name,
        "transcript": Path(transcript_path).name,
        "line": line,
        "text": text,
        **extra,
    }
    if not ledger.record(session_id, entry):
        debug(f"{hook_type}: voice ledger write failed for {msg_id} (speech goes on)")
    return msg_id


def _speak_from_hook(args: argparse.Namespace) -> None:
    """Handle --from-hook mode; a hook that cannot get the watermark lock in time stays silent."""
    try:
        _speak_from_hook_unguarded(args)
    except WatermarkBusy as e:
        # The other hook is alive and inside the critical section. Speaking
        # without the lock, or breaking it, is how a reply got spoken twice
        # (issue #14); one silent event is the cheaper failure.
        debug(f"{args.hook_type or 'stop'}: {e}; staying silent for this event")


def _speak_from_hook_unguarded(args: argparse.Namespace) -> None:
    """Read hook JSON from stdin, process transcript. WatermarkBusy propagates."""
    hook_started = time.time()  # before any wait: the stale-reply cutoff compares this
    hook_type = args.hook_type or "stop"
    debug(f"=== {hook_type} hook triggered (Python) ===")

    # Read hook JSON from stdin
    hook_input = sys.stdin.read()
    if not hook_input:
        debug("No input received")
        return

    try:
        hook_data = json.loads(hook_input)
    except json.JSONDecodeError:
        debug("Invalid JSON input")
        return

    transcript_path = hook_data.get("transcript_path", "")
    if not transcript_path or not Path(transcript_path).is_file():
        debug(f"No transcript or file not found: {transcript_path}")
        return

    # Check CLAUDE_TTS_ENABLED env
    if os.environ.get("CLAUDE_TTS_ENABLED", "1") != "1":
        debug("TTS disabled via env var")
        return

    # Detect session from transcript path
    session_id = os.environ.get("CLAUDE_TTS_SESSION", "")
    if session_id:
        _inherit_session_settings(session_id, transcript_path)
    else:
        m = re.search(r"/projects/([^/]+)/", transcript_path)
        if m:
            session_id = m.group(1)
            debug(f"Auto-detected session: {session_id}")

    if not session_id:
        debug("Could not detect session")
        return

    # Pin the canonical session ID so CLI subprocesses (slash commands) under
    # the same `claude` parent can resolve the same ID via process-tree lookup.
    # This is the single source of truth — see session.py for details.
    from claude_code_tts.session import pin_session
    pin_session(session_id)

    cfg = load_config(session_id)
    cfg.hook_started = hook_started
    claude_session = hook_data.get("session_id")
    cfg.claude_session_id = claude_session if isinstance(claude_session, str) else ""
    if cfg.claude_session_id:
        # A second session awake in the room says its own name (`claude-tts name --here`),
        # and that command finds this session's id through the pin.
        from claude_code_tts.config import claude_session_own
        from claude_code_tts.session import pin_claude_session

        pin_claude_session(cfg.claude_session_id)
        own = claude_session_own(cfg.claude_session_id)
        if own.get("muted") is True:
            debug(f"{hook_type}: this Claude session is muted on its own (claude-tts mute --here), skipping")
            return
        own_name = str(own.get("name") or "").strip()
        if own_name:
            cfg.name = own_name

    if cfg.muted:
        debug(f"{hook_type}: muted, skipping")
        return

    tool_name = hook_data.get("tool_name", "")
    agent_id = hook_data.get("agent_id", "")
    debug(
        f"{hook_type}: tool={tool_name or '-'} agent={agent_id or '-'} "
        f"transcript={Path(transcript_path).stem} session={session_id}"
    )

    # Skip intermediate speech if disabled
    if hook_type == "post_tool_use" and not cfg.intermediate:
        debug("PostToolUse: intermediate disabled, skipping")
        return
    # Note: text written before a Task/TodoWrite call used to be skipped here.
    # That text is as much for the user as any other, and the watermark keeps
    # it from being spoken twice, so every tool is treated alike now.

    # Watermark handling.
    # Keyed by transcript UUID, not session_id, so two `claude` instances
    # opened in the same folder don't thrash each other's watermark. Folder-
    # scoped session_id stays the right grain for mute/persona; per-transcript
    # is the right grain for "what have I already spoken from this file".
    transcript = Path(transcript_path)
    transcript_key = transcript.stem or session_id
    state_file = Path(f"/tmp/claude_tts_spoken_{transcript_key}.state")
    lock_dir = Path(f"/tmp/claude_tts_wm_{transcript_key}.lock")
    pending_file = Path(f"/tmp/claude_tts_spoken_{transcript_key}.pending")

    # The Stop hook's input carries the response itself (last_assistant_message,
    # Claude Code 2.1.47+), and since 2.1.286 the transcript gets that response
    # only after the hook has fired. So a Stop speaks from its input and leaves
    # a record of what it said; the hook that finds the line later skips it.
    # "Something is coming" is the record, "it came in" is the skip (JMO, 10-01).
    has_input_field = hook_type == "stop" and "last_assistant_message" in hook_data
    input_text = str(hook_data.get("last_assistant_message") or "").strip() if hook_type == "stop" else ""

    # The size before any read: a PostToolUse that finds nothing to speak marks it in
    # quiet_file. The gate in hooks/speak-intermediate.sh reads the transcript instead; an
    # installed 9.92.0 shim still reads this mark. Taken first, so a line written during this
    # hook's reads makes the mark smaller than the file and the next hook runs (see _mark_quiet).
    quiet_file = Path(f"/tmp/claude_tts_spoken_{transcript_key}.quiet")
    quiet_size = _file_size(transcript) if hook_type == "post_tool_use" else None

    watermark = _read_watermark(state_file, lock_dir, transcript)
    current_lines = _count_lines(transcript)
    debug(f"{hook_type}: watermark={watermark} current={current_lines}")

    if hook_type == "stop":
        # Brief yield to let concurrent PostToolUse finish. On a transcript
        # with no watermark and no response in the input, the scan below takes
        # the last text in the file, so give the response time to be that text.
        time.sleep(STOP_FIRST_SETTLE if watermark == 0 and not input_text else 0.1)
        watermark = _read_watermark(state_file, lock_dir, transcript)
        current_lines = _count_lines(transcript)
    elif current_lines <= watermark:
        # Claude Code writes the transcript asynchronously; right after a tool
        # call the file may not yet hold the tool_use line, let alone the text
        # before it. Hooks run async since v9.10.0, so a short wait is free.
        # Only the "nothing new at all" case waits: new lines without text is
        # the normal shape of a second tool call in the same response.
        for attempt in range(1, HOOK_REREAD_ATTEMPTS + 1):
            time.sleep(HOOK_REREAD_DELAY)
            current_lines = _count_lines(transcript)
            if current_lines > watermark:
                debug(f"{hook_type}: transcript caught up on reread {attempt}: current={current_lines}")
                break

    if current_lines <= watermark and hook_type != "stop":
        debug(f"{hook_type}: no new lines since last speak")
        _mark_quiet(quiet_file, quiet_size)
        return

    # Scan transcript for assistant text. Claude Code keeps appending while
    # this hook runs, so the scan can read lines past `current_lines`; the
    # watermark written below must cover everything the scan saw, or the
    # next hook finds the same text again (heard twice, 20 s apart, 2026-09-26).
    speakable, scanned_lines = _scan_transcript(transcript, watermark, hook_type)
    if hook_type == "post_tool_use" and not speakable:
        # Nothing below this point acts for a PostToolUse with no text: no record is
        # taken, no claim made, the watermark stays. The same bytes give the same nothing.
        _mark_quiet(quiet_file, quiet_size)

    # "It came in": the response a Stop hook spoke from its input has landed. The
    # transcript is appended in order, so the first prompt after the watermark (a
    # user line with text; a tool result is a user line too and stays in its turn)
    # splits the new lines: the old turn's tail before it, the new turn after. The
    # response, if it landed, is in the tail, whole; a tail that holds other text
    # but not the response means a different response landed and the record is
    # stale. A final message of several text blocks reaches the input as its last
    # block (unmeasured, Geordi 2026-10-01): then the tail's first line ends with
    # the spoken text and the blocks before it are what is left to speak. With no
    # tail at all, the first line after the prompt is compared whole, since Claude
    # Code has written the Stop's line late once already (2.1.286, every room spoke
    # N-1 for a day); anything else there is the new turn's reply, which may end in
    # the same words and is spoken whole (Geordi's finding 6 on b76cbf0, 2026-10-02:
    # only its first half was). A stale record is dropped under the lock and only
    # while it is still that record, key and turn: a twin Stop may be writing a new
    # one. With no prompt yet the line may still land, so a record nothing
    # matched stays, with no age limit (see _read_pending). A landed line found
    # after unread text in the tail is taken the same way, record and watermark in
    # one locked step; the hook whose take moved the watermark owns the unread
    # lines it moved past, from the watermark it moved to the landed line, and
    # speaks them without another claim, even when it then loses the utterance
    # claim to a twin (they are its alone by the take; heard after the twin's
    # reply then). A twin whose take moved nothing owns none of them and drops
    # them. Only that span is owned: a lagged PostToolUse that claimed a line
    # between this hook's scan and its take moved the watermark past it first,
    # and that line is not spoken again (Geordi, round four). An owner that dies
    # between its take and its speech loses those lines for good; a twin cannot
    # tell that from an owner about to speak, and recovering would double every
    # time the owner lives, so it does not try. Leaving the watermark for a later
    # claim instead reopened the twin race the one-step take closes (round three).
    landed_line: int | None = None
    owned_through: int | None = None
    owned_from = 0
    landed_key: str | None = None
    landed_prompt = ""
    pending, pending_prompt = _read_pending_record(pending_file)
    if pending and speakable:
        match: str | None = None
        idx: int | None = None
        boundary = _first_prompt_line(transcript, watermark, speakable[-1][0]) if watermark > 0 else None
        tail = [i for i, (ln, _, _) in enumerate(speakable) if boundary is None or ln < boundary]
        if tail:
            idx = next((i for i in tail if _landed_match(speakable[i][2], pending) == ""), None)
            if idx is not None:
                match = ""
            else:
                match = _landed_match(speakable[tail[0]][2], pending)
                if match:
                    idx = tail[0]
        elif _landed_match(speakable[0][2], pending) == "":
            idx, match = 0, ""
        if idx is None and boundary is not None:
            debug(f"{hook_type}: the Stop hook's spoken response did not land before the next prompt; "
                  "dropping its record")
            _clear_pending_if_record(pending_file, lock_dir, pending, pending_prompt)
        if idx is not None:
            # Taking the line clears the record and moves the watermark past it
            # in one step under the lock. Two hooks fired for one event (2026-10-01)
            # found the line together; the first cleared the record, the second
            # read no record before the first had moved the watermark, and spoke it.
            # Both twins of one event can get here and both take the line: the take is
            # idempotent under the watermark lock (the record is cleared, the watermark
            # only moves forward), so it runs before the spoken-store claim below and is
            # the one thing a hook that then loses that claim has done.
            line_no, source, msg_text = speakable[idx]
            landed_line = line_no
            landed_key = pending
            landed_prompt = pending_prompt
            owned = _take_landed(state_file, lock_dir, pending_file, line_no, advance_past=not match,
                                 record=(pending, pending_prompt))
            if match:
                debug(f"{hook_type}: line {line_no} ends with the response the Stop hook spoke; speaking what precedes it")
                speakable[idx] = (line_no, source, match)
            elif idx and owned is not None:
                debug(f"{hook_type}: line {line_no} is the response the Stop hook spoke from its input, skipping; "
                      f"the {idx} unread line(s) before it are this hook's to speak")
                owned_through = line_no
                owned_from = owned
                del speakable[idx]
            elif idx:
                debug(f"{hook_type}: line {line_no} is the response the Stop hook spoke from its input, skipping; "
                      f"another hook moved past the {idx} unread line(s) before it")
                del speakable[: idx + 1]
            else:
                debug(f"{hook_type}: line {line_no} is the response the Stop hook spoke from its input, skipping")
                del speakable[idx]
    # A record nothing matched stays until the next claim overwrites it. Wiping it on
    # every Stop let a second Stop for the same event claim and speak again, and ageing
    # it out by the clock (an hour, through 9.41.4) re-spoke a whole reply: the person
    # came back after two hours, the first hook of the new turn met the landed line, the
    # record that would have skipped it had been dropped unread (2026-10-02 18:05 PDT).

    # "Something is coming": the Stop hook has the response but the file does not.
    from_input = False
    prompt_id = str(hook_data.get("prompt_id") or "")
    if input_text:
        if (
            landed_key is not None
            and _pending_key(input_text) == landed_key
            and (not landed_prompt or not prompt_id or landed_prompt == prompt_id)
        ):
            # This very response landed, and the hook that recorded it spoke it. Same
            # turn only: the same words as the next turn's reply (no tool call between,
            # so this Stop is the first hook to see the last turn's line) are a new reply.
            pass
        elif speakable and _same_text(speakable[-1][2], input_text):
            pass  # landed already; spoken from the file as before
        elif (taken := _taken_this_turn(transcript, watermark, input_text)) is not None:
            # Landed already and behind the watermark: a hook that fired as the turn ended (a
            # tool's PostToolUse, late) found the reply in the file, spoke it and moved the mark
            # past it between this hook's two reads. Its claim is keyed by the message, this
            # one's by the turn, so the store cannot join them; the file can. JMO heard one reply
            # twice that way (2026-11-20 00:19Z, the jmo room).
            debug(f"{hook_type}: the response landed at line {taken}, behind the watermark another hook "
                  "moved; it spoke it, not speaking it again")
            return
        else:
            from_input = True
            if watermark == 0:
                speakable = []  # the reverse scan found an older text, not this response
    elif not speakable and hook_type == "stop" and not has_input_field:
        # No response field in the input (Claude Code before 2.1.47). Since
        # 2.1.286 the response reaches the transcript in the same second the
        # Stop hook fires, usually after the hook has read the file, so "no
        # text yet" means "not written yet" until the budget is spent; a Stop
        # that gave up here once moved the watermark past the turn and the
        # next hook spoke the response one message late. A field that is
        # present but empty means the turn ended without a response: no wait.
        for attempt in range(1, STOP_REREAD_ATTEMPTS + 1):
            time.sleep(STOP_REREAD_DELAY)
            speakable, scanned_lines = _scan_transcript(transcript, watermark, hook_type)
            if speakable:
                debug(f"stop: response landed on reread {attempt}: current={scanned_lines}")
                break
    current_lines = max(current_lines, scanned_lines)
    if from_input:
        speakable.append((current_lines, "input", input_text))

    # One claim per utterance, in the spoken store, before this hook touches
    # anything. Two Stop hooks for one event carry the same stdin (every Stop of
    # a session whose settings were rewritten while it ran, 2026-10-01); a Stop
    # whose last text is its input's response keys it by the turn (prompt_id),
    # whether it read the text from the input or found it landed in the file, so
    # twins that split across the two share one key. Any other text is keyed by
    # its assistant message id, else its transcript line. "Done." in two turns
    # is two keys. The landed-line record (.pending) stays for a line that lands
    # later; the store never joins a file key to an input key.
    claim: spoken.Claim | None = None
    claimed: tuple[int, str, str] | None = None
    if speakable:
        claimed = speakable[-1]
        c_line, c_source, c_text = claimed
        hook_session = str(hook_data.get("session_id") or transcript_key)
        if input_text and (c_source == "input" or _same_text(c_text, input_text)):
            message_key = f"prompt:{prompt_id}" if prompt_id else "input"
            if not prompt_id:
                debug("stop: no prompt_id in the hook input; the claim is keyed by session and text alone")
        else:
            message_key = _message_key(transcript, c_line)
        claim = spoken.claim(spoken.hook_dir(), spoken.utterance_key(hook_session, message_key, c_text),
                             spoken.HOOK_TTL_S)
        if claim is None:
            # The hook that loses the claim does nothing more: no .pending
            # record, no watermark move. (Taking a landed line, above, it may
            # have done; that step is idempotent and its twin does the same.) The winner does both for this very
            # utterance; a loser that rewrote the record or moved the watermark
            # could re-arm a record the winner's landed line already cleared,
            # or cover a line the winner has not read yet.
            debug(f"{hook_type}: another hook already claimed this utterance (line {c_line} {c_source}), not speaking it")
            if owned_through is not None:
                mine = [e for e in speakable if e[1] != "input" and owned_from <= e[0] <= owned_through]
                if mine:
                    # Its take already moved the watermark past these; speaking them must not
                    # move it again, or the winner's own line, further on, reads as taken
                    # (Geordi, round five: the reply was lost that way).
                    debug(f"{hook_type}: but the {len(mine)} line(s) this hook's take moved past are its alone; speaking them")
                    _speak_claimed(hook_type, mine, None, current_lines, watermark, state_file, lock_dir, landed_line,
                                   cfg, session_id, transcript_path,
                                   owned_through=owned_through, owned_from=owned_from, advance=False)
            return
        if not claim.stored:
            if spoken.first_unusable_notice(spoken.hook_dir()):
                debug(f"INFO: spoken store unusable at {spoken.hook_dir()} (not ours, or not writable); "
                      "doubled hooks are not suppressed until it is fixed. Said once per user.")
            debug(f"{hook_type}: spoken store unusable at {spoken.hook_dir()}, speaking unclaimed")
        if from_input:
            # "Something is coming": the record the hook that finds the line later skips it by.
            _write_pending(pending_file, input_text, prompt_id)
            debug(f"stop: response from the hook input ({len(input_text)} chars), not in the transcript yet")
            swept = _sweep_pending_orphans(pending_file)
            if swept:
                debug(f"stop: dropped {swept} pending record(s) older than {PENDING_ORPHAN_AGE_S / 86400:.0f} days")

    queued = False
    try:
        queued = _speak_claimed(
            hook_type, speakable, claimed, current_lines, watermark, state_file, lock_dir, landed_line, cfg,
            session_id, transcript_path, owned_through=owned_through, owned_from=owned_from,
        )
    finally:
        if claim is not None and not queued:
            # Nothing reached the queue or the speaker (an exception, the daemon
            # down, too short, taken by another hook meanwhile): give the claim
            # back so a retry speaks, and drop a record nobody spoke.
            claim.release()
            if from_input:
                _clear_pending_if(pending_file, lock_dir, input_text)


def _message_key(transcript: Path, line_no: int) -> str:
    """The assistant message id of the transcript line, else the line number."""
    try:
        with open(transcript) as f:
            for idx, line in enumerate(f):
                if idx == line_no:
                    data = json.loads(line)
                    mid = (data.get("message") or {}).get("id") if isinstance(data, dict) else None
                    return f"message:{mid}" if mid else f"line:{line_no}"
    except (OSError, ValueError, AttributeError):
        pass
    return f"line:{line_no}"


def _clear_pending_if(pending_file: Path, lock_dir: Path, text: str) -> None:
    """Clear the record under the lock, only if it is still the record of `text`."""
    _watermark_lock(lock_dir)
    try:
        if _read_pending_record(pending_file)[0] == _pending_key(text):
            _clear_pending(pending_file)
    finally:
        _watermark_unlock(lock_dir)


def _clear_pending_if_record(pending_file: Path, lock_dir: Path, key: str, prompt_id: str) -> None:
    """Clear the record under the lock, only if it is still this record: same key, same turn.

    The key alone is not the record's identity: a twin Stop of the next turn can write
    the same words under a new prompt_id between this hook's read and its drop, and that
    record is a fresh one that must stay.
    """
    _watermark_lock(lock_dir)
    try:
        if _read_pending_record(pending_file) == (key, prompt_id):
            _clear_pending(pending_file)
    finally:
        _watermark_unlock(lock_dir)


def _first_prompt_line(transcript: Path, start: int, end: int) -> int | None:
    """The index of the first prompt in transcript lines [start, end), or None.

    A prompt is a user line the person wrote: not marked isMeta (something Claude
    Code injected) and with no tool_result block (a tool result belongs to the turn
    it is in, whatever else rides on its line). Its content is a non-empty string, or
    a list with a block that says something (an image, a text block with text). A
    Stop hook's response lands before anything the next turn writes, so the prompt
    splits what the hook sees into the old turn's tail and the new turn.
    """
    try:
        with open(transcript) as f:
            for idx, line in enumerate(f):
                if idx >= end:
                    break
                if idx >= start and _is_prompt_line(line):
                    return idx
    except OSError:
        return None
    return None


def _is_prompt_line(line: str) -> bool:
    """Is this transcript line a prompt the person wrote? See _first_prompt_line."""
    try:
        data = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return False
    if not (isinstance(data, dict) and data.get("type") == "user" and not data.get("isMeta")):
        return False
    content = (data.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    return isinstance(content, list) and not any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    ) and any(
        isinstance(b, dict) and (b.get("type") != "text" or str(b.get("text", "")).strip())
        for b in content
    )


def _taken_this_turn(transcript: Path, watermark: int, response: str) -> int | None:
    """The line of `response` if it is this turn's last text and already behind the watermark.

    A line behind the watermark was taken by the hook that moved it there. This turn starts at
    the last prompt in the file; a prompt at or past the watermark leaves nothing of this turn
    behind it, and a file with no prompt judges nothing taken: the same words in an older turn
    are a new reply.
    """
    if watermark <= 0:
        return None
    try:
        with open(transcript) as f:
            lines = f.readlines()
    except OSError:
        return None
    start = next((i for i in range(len(lines) - 1, -1, -1) if _is_prompt_line(lines[i])), None)
    if start is None or start >= watermark:
        return None
    found, _ = _scan_transcript(transcript, start + 1, "post_tool_use")
    before = [e for e in found if e[0] < watermark]
    if before and _same_text(before[-1][2], response):
        return before[-1][0]
    return None


def _speak_claimed(
    hook_type: str,
    speakable: list[tuple[int, str, str]],
    claimed: tuple[int, str, str] | None,
    current_lines: int,
    watermark: int,
    state_file: Path,
    lock_dir: Path,
    landed_line: int | None,
    cfg: TTSConfig,
    session_id: str,
    transcript_path: str,
    owned_through: int | None = None,
    owned_from: int = 0,
    advance: bool = True,
) -> bool:
    """The hook's speech once its utterance is claimed; True when something was queued or played.

    session_id and transcript_path only feed the voice ledger: every exit here that has text
    records the text it accepted, before the filter, and mints the id the queue message carries.

    owned_from..owned_through: the span this hook's take of the landed line moved the
    watermark across; the lines in it are this hook's already, claimed by that take, not
    by the usual read-compare-write here, and a PostToolUse reads them before its last
    text as a Stop reads unspoken intermediates. With advance False nothing here writes
    the watermark: the take did, and the caller lost the utterance claim for the rest.
    """
    from claude_code_tts.audio import speak
    from claude_code_tts.filter import filter_text

    if hook_type == "stop":
        # A PostToolUse that lagged can have claimed and spoken an intermediate
        # after this hook read the watermark; read-compare-write under the lock,
        # so what it took is not spoken again (pre-existing, found in review).
        speakable = _claim_lines(state_file, lock_dir, speakable, current_lines, owned_through, owned_from, write=advance)
        if claimed is not None and claimed not in speakable:
            debug(f"stop: line {claimed[0]} was taken by another hook meanwhile")
            claimed = None
    if not speakable and current_lines <= watermark:
        if advance:
            _write_watermark(state_file, lock_dir, current_lines)
        debug(f"{hook_type}: no new lines since last speak")
        return False
    if not speakable:
        if hook_type == "stop":
            if advance:
                _write_watermark(state_file, lock_dir, current_lines)
        elif landed_line is not None:
            debug(f"PostToolUse: watermark past the landed response at line {landed_line}")
        debug(f"{hook_type}: no assistant text in lines {watermark}..{current_lines}")
        return False

    for line_no, source, msg_text in speakable:
        debug(f"{hook_type}: line {line_no} {source} {len(msg_text)} chars: {msg_text[:100]!r}")

    if hook_type == "stop":
        text_line, _, text = speakable[-1]
        unspoken = [t for _, _, t in speakable[:-1]]
    else:
        text_line, _, text = speakable[-1]
        # A PostToolUse speaks its last text; the lines its take of a landed line moved
        # past are its alone and would otherwise never be heard (Geordi, round five).
        unspoken = [t for ln, _, t in speakable[:-1]
                    if owned_through is not None and owned_from <= ln <= owned_through]

    # For stop hooks: if this is a PAI response, speak body then 🗣️ summary.
    if hook_type == "stop":
        pai_summary = extract_pai_summary(text)
        if pai_summary:
            # Strip all 🗣️ lines from body (labeled and label-less)
            _head = "\U0001F5E3\ufe0f?"
            body = re.sub(r"^\s*" + _head + r"\s*.*$", "", text, flags=re.MULTILINE).strip()
            body_notes = filter_text(body) if body else ""
            if body_notes and len(body_notes) >= 10:
                combined = body_notes.rstrip() + " " + pai_summary
            else:
                combined = pai_summary
            if advance:
                _write_watermark(state_file, lock_dir, current_lines)
            _ledger_record(session_id, cfg, hook_type, transcript_path, text_line, text, spoken_chars=len(combined))
            ok = speak(combined, cfg) is not False
            debug(f"stop: PAI summary detected, speaking: {pai_summary[:80]}")
            return ok and claimed is not None

    # Filter and check length
    cliff_notes = filter_text(text)
    if not cliff_notes or len(cliff_notes) < 10:
        if hook_type == "stop":
            if advance:
                _write_watermark(state_file, lock_dir, current_lines)
        _ledger_record(
            session_id, cfg, hook_type, transcript_path, text_line, text,
            skipped="too_short", spoken_chars=len(cliff_notes),
        )
        debug(f"{hook_type}: text too short after filtering")
        return False

    # Intermediate texts that no PostToolUse hook spoke would otherwise be
    # dropped here without a trace. With intermediate on, the Stop hook reads
    # them in order before the final response; either way it says how many.
    owned_notes = ""  # a PostToolUse's owned lines, spoken even if its newer text is taken
    if unspoken:
        if cfg.intermediate:
            parts = [filter_text(t) for t in unspoken]
            parts = [p for p in parts if p and len(p) >= 10]
            debug(f"{hook_type}: {len(unspoken)} unspoken intermediate texts, speaking {len(parts)} before the response")
            if parts:
                owned_notes = " ".join(parts)
                cliff_notes = owned_notes + " " + cliff_notes
        else:
            debug(f"{hook_type}: {len(unspoken)} unspoken intermediate texts skipped (intermediate off)")

    # Claim the lines before speaking. Async hooks overlap, so two PostToolUse
    # hooks can both read the same text; the claim makes exactly one of them
    # speak it. A Stop advances the watermark to the end of the file unless the
    # take already moved it past what this hook read (advance=False).
    if hook_type == "stop":
        if advance:
            _write_watermark(state_file, lock_dir, current_lines)
    elif owned_through is not None and owned_from <= text_line <= owned_through:
        if advance:
            _write_watermark(state_file, lock_dir, current_lines)
        debug(f"PostToolUse: line {text_line} is this hook's by the take of the landed line; watermark updated to {current_lines}")
    elif not _claim_watermark(state_file, lock_dir, text_line, current_lines):
        debug(f"PostToolUse: line {text_line} already claimed by another hook, skipping")
        if owned_notes:
            # The newer text went to another hook, the owned lines before it did not:
            # they are this hook's alone by its take, which already moved the watermark
            # past them, so they are spoken here and nothing is written (Geordi, round six).
            debug(f"PostToolUse: speaking the {len(unspoken)} owned line(s) before it all the same")
            # The ledger line is for the owned lines alone: the newer text is the other
            # hook's, and its record is that hook's to write.
            owned_last = max(ln for ln, _, _ in speakable[:-1]
                             if owned_through is not None and owned_from <= ln <= owned_through)
            _ledger_record(session_id, cfg, hook_type, transcript_path, owned_last, " ".join(unspoken),
                           spoken_chars=len(owned_notes), owned_only=True)
            speak(owned_notes, cfg)
        return False
    else:
        debug(f"PostToolUse: watermark updated to {current_lines}")

    _ledger_record(
        session_id, cfg, hook_type, transcript_path, text_line, text,
        spoken_chars=len(cliff_notes), **({"unspoken": unspoken} if unspoken else {}),
    )
    if speak(cliff_notes, cfg) is False:
        debug(f"{hook_type}: nothing queued (daemon not healthy); the claim is given back")
        return False
    debug(f"{hook_type}: speech queued/played ({len(cliff_notes)} chars)")
    # Speech went out; the claim stands only if it was the claimed utterance that went.
    return claimed is not None


# How long a PostToolUse hook waits for the transcript to catch up when it
# finds nothing new at all. Hooks run async, so this never delays Claude Code.
HOOK_REREAD_ATTEMPTS = 3
HOOK_REREAD_DELAY = 0.2
# How long a Stop hook waits for the response to reach the transcript when the
# file has grown but holds no new text yet: 20 x 0.25 s. Measured on 2.1.286 the
# response lands within a second of the hook; a turn with no final text at all
# (rare) pays the whole 5 s, unheard, because the hook is async.
STOP_REREAD_ATTEMPTS = 20
STOP_REREAD_DELAY = 0.25
# A Stop on a transcript with no watermark yet speaks the last text in the file;
# this is how long it lets the response become that text first.
STOP_FIRST_SETTLE = 1.0


def _same_text(a: str, b: str) -> bool:
    """Is the transcript text `a` the response `b` that a Stop hook spoke from its input?

    Equal after spoken.normalize, nothing looser: a containment rule took an
    intermediate for the response once (review of 9.38.0) and lost the first
    block of a two-block message.
    """
    na = spoken.normalize(a)
    return bool(na) and na == spoken.normalize(b)


def _pending_key(text: str) -> str:
    """What the pending record holds: the length and digest of the normalized text, not the text."""
    norm = spoken.normalize(text)
    return f"{len(norm)} {hashlib.sha256(norm.encode()).hexdigest()}"


def _landed_match(landed: str, pending: str) -> str | None:
    """How the transcript text `landed` relates to the pending record of a spoken response.

    None: unrelated. "": the response itself, nothing left to speak. Otherwise
    the text before the response: the landed message ended with the spoken
    block, and the blocks before it are returned, words joined by one space.
    The split is at a word boundary of the landed text and each candidate tail
    goes through the one normalize, so a case fold that changes a word's
    length (German sharp s) cannot cut the prefix in the wrong place.
    """
    try:
        plen_s, pdigest = pending.split(" ", 1)
        plen = int(plen_s)
    except ValueError:
        return None
    if _pending_key(landed) == pending:
        return ""
    words = landed.split()
    tail_len = -1  # length of normalize(" ".join(words[i:])), built from the end
    for i in range(len(words) - 1, 0, -1):
        tail_len += len(words[i].casefold()) + 1
        if tail_len > plen:
            break
        if tail_len == plen:
            tail = spoken.normalize(" ".join(words[i:]))
            if hashlib.sha256(tail.encode()).hexdigest() == pdigest:
                return " ".join(words[:i])
    return None


def _read_pending(pending_file: Path) -> str:
    """The record of the response the last Stop hook spoke, if its line has not landed yet.

    No age limit (design v2, planted case 3): the line lands within a second, but the first
    hook to read it can be the next turn's, hours later. Until 9.39.6 a record older than an
    hour was dropped unread, and the reply spoken from the input was spoken again from the
    file after a long idle. The record is cleared when its line lands, overwritten by the
    next Stop that speaks from its input, and keyed by transcript, so another file never
    reads it.
    """
    return _read_pending_record(pending_file)[0]


def _read_pending_record(pending_file: Path) -> tuple[str, str]:
    """(length-and-digest key, prompt_id) of the record; ("", "") when there is none.

    The prompt_id names the turn whose Stop spoke it (empty in a record from 9.39.7 or
    older, or from a Claude Code that sends none), so a later turn that says the same
    words is not taken for the response that landed.
    """
    try:
        parts = pending_file.read_text().split()
    except OSError:
        return "", ""
    if len(parts) < 2:
        return "", ""
    return f"{parts[0]} {parts[1]}", parts[2] if len(parts) > 2 else ""


def _take_landed(state_file: Path, lock_dir: Path, pending_file: Path, line_no: int, advance_past: bool,
                 record: tuple[str, str] | None = None) -> int | None:
    """Clear the record of a spoken response and move the watermark to its line, under the lock.

    With advance_past the watermark lands after the line (nothing left to speak
    there); without it, on the line, so that the prefix left to speak is claimed
    by exactly one hook through the usual read-compare-write. The watermark never
    moves backwards here. The record is cleared only while it is still `record`
    (a twin may have written a fresh one meanwhile). Returns the watermark this
    call moved from when it moved it, else None: the lines from there to the landed
    line are then this hook's to speak, and no others.
    """
    _watermark_lock(lock_dir)
    try:
        if record is None or _read_pending_record(pending_file) == record:
            _clear_pending(pending_file)
        wm = _load_watermark(state_file)
        if wm is None:
            debug(f"Watermark unreadable at {state_file.name}: not taking line {line_no}")
            return None
        target = line_no + 1 if advance_past else line_no
        if target > wm and _store_watermark(state_file, target):
            return wm
        return None
    finally:
        _watermark_unlock(lock_dir)


def _write_pending(pending_file: Path, text: str, prompt_id: str = "") -> None:
    """Record the spoken response as length, digest and turn, in a file only this user can read."""
    try:
        fd = os.open(pending_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    except OSError:
        return
    with os.fdopen(fd, "w") as f:
        f.write(_pending_key(text) + (f" {prompt_id}" if prompt_id and " " not in prompt_id else ""))


PENDING_ORPHAN_AGE_S = 30 * 86400.0


def _sweep_pending_orphans(pending_file: Path, now: float | None = None) -> int:
    """Remove the other transcripts' records older than PENDING_ORPHAN_AGE_S; the number removed.

    Hygiene, not semantics: a record whose transcript is never read again (the session
    ended, the room was removed) has no hook left to drop it, so the Stop that writes a
    record sweeps its neighbours. A session resumed after a month speaks its landed line
    once more, at worst; the record just written is never that old.
    """
    t = time.time() if now is None else now
    removed = 0
    try:
        candidates = list(pending_file.parent.glob("claude_tts_spoken_*.pending"))
    except OSError:
        return 0
    for p in candidates:
        if p == pending_file:
            continue
        try:
            if t - p.stat().st_mtime > PENDING_ORPHAN_AGE_S:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _clear_pending(pending_file: Path) -> None:
    try:
        pending_file.unlink()
    except OSError:
        pass


def _count_lines(path: Path) -> int:
    """Count lines in a file."""
    try:
        with open(path, "rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def _file_size(path: Path) -> int | None:
    """The file's size in bytes, or None when it cannot be read."""
    try:
        return os.stat(path).st_size
    except OSError:
        return None


def _mark_quiet(quiet_file: Path, size: int | None) -> None:
    """Record that a PostToolUse found nothing to speak in the transcript's first `size` bytes.

    The 9.92.0 shim read it: a subagent's PostToolUse whose transcript is still that size, and
    no newer than this mark, exited without starting Python. hooks/speak-intermediate.sh no
    longer reads it (the gate checks the transcript, the watermark and the pins, and skips
    where this function's caller would speak nothing), so nothing in this repo reads the mark.
    It is still written for a shim installed before the gate. The transcript is only appended
    to, so any new line changes the size and the next hook scans as before.
    """
    if size is not None:
        _store_watermark(quiet_file, size)


def _load_watermark(state_file: Path) -> int | None:
    """The watermark as stored: 0 when no file, None when the file cannot be read as a number.

    None is "unknown", never 0: a hook that read an unreadable mark as 0 was free
    to speak the whole transcript again (issue #14). Every caller treats unknown
    as "speak nothing new".
    """
    if not state_file.exists():
        return 0
    try:
        return int(state_file.read_text().strip())
    except (ValueError, OSError):
        return None


def _store_watermark(state_file: Path, value: int) -> bool:
    """Write the watermark in one step: a sibling temp file, then os.replace onto the state file.

    A reader under the lock never sees an empty or half-written file (Path.write_text
    truncates first, then writes). Only this user can read the temp file.
    """
    tmp = state_file.with_name(f"{state_file.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(str(value))
        os.replace(tmp, state_file)
        return True
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def _read_watermark(state_file: Path, lock_dir: Path, transcript: Path) -> int:
    """Read the watermark under the lock; unknown reads as the end of the transcript."""
    _watermark_lock(lock_dir)
    try:
        current = _count_lines(transcript)
        wm = _load_watermark(state_file)
        if wm is None:
            debug(f"Watermark unreadable at {state_file.name}: treating it as {current}, nothing new")
            return current

        # Auto-reset stale watermark: the one write that moves the mark back, because
        # the transcript it counted is gone (a shorter file under the same name).
        if wm > current:
            debug(f"Watermark reset: was {wm} but transcript only has {current} lines")
            wm = 0
            _store_watermark(state_file, 0)
        return wm
    finally:
        _watermark_unlock(lock_dir)


def _write_watermark(state_file: Path, lock_dir: Path, line_count: int) -> None:
    """Advance the watermark to `line_count` under the lock; it never moves back.

    A lagged hook that found nothing new writes its own, older line count; before
    this check that count could sit below the previous prompt and the landed reply
    was spoken a second time (issue #14). An unreadable mark is replaced.
    """
    _watermark_lock(lock_dir)
    try:
        wm = _load_watermark(state_file)
        if wm is None or line_count > wm:
            _store_watermark(state_file, line_count)
    finally:
        _watermark_unlock(lock_dir)


def _claim_lines(
    state_file: Path, lock_dir: Path, speakable: list[tuple[int, str, str]], line_count: int,
    owned_through: int | None = None, owned_from: int = 0, write: bool = True,
) -> list[tuple[int, str, str]]:
    """Advance the watermark to `line_count` and return the entries another hook has not claimed.

    Read-compare-write under the lock, for the Stop hook: an entry whose line
    is already below the watermark was spoken by a PostToolUse meanwhile. An
    entry from the hook's input has no line in the file yet and always stays,
    and so does one in `owned_from`..`owned_through`, claimed by this hook's
    take of the landed line.
    """
    _watermark_lock(lock_dir)
    try:
        wm = _load_watermark(state_file)
        if wm is None:
            # Unknown mark: only what the input carries is surely unspoken.
            debug(f"Watermark unreadable at {state_file.name}: keeping the input entries only")
            kept = [e for e in speakable if e[1] == "input"]
        else:
            kept = [e for e in speakable
                    if e[1] == "input" or e[0] >= wm or (owned_through is not None and owned_from <= e[0] <= owned_through)]
        if write and (wm is None or line_count > wm):
            _store_watermark(state_file, line_count)
        return kept
    finally:
        _watermark_unlock(lock_dir)


def _claim_watermark(state_file: Path, lock_dir: Path, text_line: int, line_count: int) -> bool:
    """Advance the watermark past `line_count` unless `text_line` is already spoken.

    Read-compare-write under the lock, so of several async hooks that found
    the same text exactly one wins. Returns True for the winner.
    """
    _watermark_lock(lock_dir)
    try:
        wm = _load_watermark(state_file)
        if wm is None:
            debug(f"Watermark unreadable at {state_file.name}: not claiming line {text_line}")
            return False
        if text_line < wm:
            return False
        if line_count > wm:
            _store_watermark(state_file, line_count)
        return True
    finally:
        _watermark_unlock(lock_dir)


# How long a hook waits for another hook that holds the watermark lock, and how old
# the lock directory must be before it counts as left behind by a dead process. The
# lock used to be broken after the contender's own 20 misses (about a second), whoever
# still held it: a holder on a slow disk lost the lock mid-write (issue #14).
WATERMARK_LOCK_WAIT = 2.0
WATERMARK_LOCK_STALE = 5.0


class WatermarkBusy(Exception):
    """Another hook has held the watermark lock for the whole wait; this hook stays silent."""


def _watermark_lock(lock_dir: Path) -> None:
    """Acquire the mkdir lock (works on macOS and Linux).

    A lock whose directory is older than WATERMARK_LOCK_STALE has no live holder
    and is removed. A younger one is waited for up to WATERMARK_LOCK_WAIT, then
    WatermarkBusy is raised: silence for one event costs less than two hooks
    inside the critical section at once.
    """
    deadline = time.monotonic() + WATERMARK_LOCK_WAIT
    while True:
        try:
            lock_dir.mkdir()
            return
        except FileExistsError:
            pass
        try:
            age = time.time() - lock_dir.stat().st_mtime
        except OSError:
            continue  # released between the mkdir and the stat; try again now
        if age > WATERMARK_LOCK_STALE:
            debug(f"Watermark lock {lock_dir.name} is {age:.0f}s old with no live holder: removing it")
            shutil.rmtree(lock_dir, ignore_errors=True)
            continue
        if time.monotonic() >= deadline:
            raise WatermarkBusy(f"{lock_dir.name} held by another hook for {WATERMARK_LOCK_WAIT:.0f}s")
        time.sleep(0.05)


def _watermark_unlock(lock_dir: Path) -> None:
    """Release mkdir-based lock."""
    shutil.rmtree(lock_dir, ignore_errors=True)


@dataclass
class _MessageGroup:
    """One assistant message as it appears across transcript lines."""

    line: int
    texts: list[str] = field(default_factory=list)
    summaries: list[str] = field(default_factory=list)
    redacted: bool = False


def _speakable_messages(transcript: Path, watermark: int, hook_type: str) -> list[tuple[int, str, str]]:
    """Return (line_no, source, text) for each assistant message worth speaking (see _scan_transcript)."""
    return _scan_transcript(transcript, watermark, hook_type)[0]


def _scan_transcript(transcript: Path, watermark: int, hook_type: str) -> tuple[list[tuple[int, str, str]], int]:
    """Return speakable assistant messages and the number of transcript lines read.

    Each message is (line_no, source, text), line_no being the 0-based index
    of the line it was read from. The line count is what a watermark must be
    set to so that every line this scan looked at counts as covered.

    Claude Code writes one transcript line per content block, so the blocks
    of one API response are grouped by message id here. A message is spoken
    from its text blocks when it has any. Since Claude Code 2.1.278 (seen with
    Fable 5.1 on 2026-09-21) the prose before a tool call is sometimes stored
    not as text but as a short non-empty `thinking` block, next to the model's
    real reasoning stored with empty content and only a signature. In that
    shape the non-empty block is what the user was shown, so it is spoken;
    transcripts that keep full reasoning never match it. `source` is "text"
    or "thinking-summary". For a Stop hook with no watermark only the last
    message is returned, as before.
    """
    try:
        with open(transcript) as f:
            all_lines = f.readlines()
    except OSError:
        return [], 0

    if hook_type == "stop" and watermark == 0:
        # No watermark: scan in reverse for last assistant message with text
        for idx in range(len(all_lines) - 1, -1, -1):
            text = _parse_assistant_text(all_lines[idx])
            if text:
                return [(idx, "text", text)], len(all_lines)
        return [], len(all_lines)

    order: list[str] = []
    groups: dict[str, _MessageGroup] = {}
    for idx in range(watermark, len(all_lines)):
        try:
            data = json.loads(all_lines[idx])
        except (json.JSONDecodeError, ValueError):
            continue
        if data.get("type") != "assistant":
            continue
        message = data.get("message") or {}
        content = message.get("content")
        key = message.get("id") or data.get("uuid") or f"line-{idx}"
        group = groups.get(key)
        if group is None:
            group = groups[key] = _MessageGroup(line=idx)
            order.append(key)
        if isinstance(content, str):
            if content.strip():
                group.texts.append(content)
                group.line = idx
            continue
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "text" and item.get("text", "").strip():
                group.texts.append(item["text"])
                group.line = idx
            elif kind == "thinking":
                body = (item.get("thinking") or "").strip()
                if body and item.get("signature"):
                    group.summaries.append(body)
                    if not group.texts:
                        group.line = idx
                elif not body:
                    group.redacted = True

    result: list[tuple[int, str, str]] = []
    for key in order:
        group = groups[key]
        if group.texts:
            result.append((group.line, "text", " ".join(group.texts)))
        elif group.redacted and group.summaries:
            result.append((group.line, "thinking-summary", " ".join(group.summaries)))
    return result, len(all_lines)


def _extract_assistant_text(transcript: Path, watermark: int, hook_type: str) -> str:
    """Extract the last speakable assistant text after watermark (see _speakable_messages)."""
    found = _speakable_messages(transcript, watermark, hook_type)
    return found[-1][2] if found else ""


def _parse_assistant_text(line: str) -> str:
    """Parse a transcript JSONL line for assistant text content."""
    try:
        data = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return ""

    if data.get("type") != "assistant":
        return ""

    content = data.get("message", {}).get("content")
    if not content:
        return ""

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        texts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return " ".join(texts) if texts else ""

    return ""


def cmd_audition(args: argparse.Namespace) -> None:
    """Interactive voice audition tool."""
    import termios
    import tty

    from claude_code_tts.audio import (
        daemon_healthy,
        detect_player,
        generate_speech,
        player_command,
        write_queue_message,
    )

    temp_file = Path(f"/tmp/tts_audition_{os.getpid()}.wav")
    use_queue = getattr(args, "queue", False)

    speed = getattr(args, "speed", None) or 1.5
    method = "playback"
    custom_text = getattr(args, "text", None)
    text = custom_text or (
        "Three hidden keys open three secret gates, wherein the errant "
        "will be tested for worthy traits. And those with the skill to "
        "survive these straits will reach the end where the prize awaits."
    )

    def cleanup() -> None:
        temp_file.unlink(missing_ok=True)

    import atexit
    atexit.register(cleanup)

    def queue_speak(
        clip_text: str,
        voice_kokoro: str = "",
        voice_kokoro_blend: str = "",
        voice_piper: str = "",
        speaker: int = -1,
    ) -> None:
        """Send text through daemon queue with specific voice settings."""
        if not daemon_healthy():
            print("  Daemon not running (start with: claude-tts daemon start)")
            return
        cfg = TTSConfig(
            mode="queue",
            speed=speed,
            speed_method=method,
            voice_kokoro=voice_kokoro,
            voice_kokoro_blend=voice_kokoro_blend,
            voice=voice_piper or "en_US-hfc_male-medium",
            session_id="audition",
            project_name="audition",
        )
        if speaker >= 0:
            # The daemon reads speaker from the queue JSON directly
            pass
        write_queue_message(clip_text, cfg)
        # Brief pause so queue messages don't pile up
        time.sleep(0.5)

    def _kokoro_display_name(voice: str) -> str:
        """Convert 'am_adam' to 'Adam'."""
        raw = voice.split("_", 1)[1] if "_" in voice else voice
        return " ".join(w.capitalize() for w in raw.replace("_", " ").split())

    def play_clip(wav: Path, rate: float = 1.0) -> subprocess.Popen | None:
        """Play WAV and return the process."""
        player = detect_player()
        if not player:
            return None
        cmd = player_command(player, wav, rate)
        return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def wait_with_skip(proc: subprocess.Popen | None) -> bool:
        """Wait for process, return True if skipped via space."""
        if not proc:
            return False
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            while proc.poll() is None:
                # Check for space key (non-blocking read)
                import select
                if select.select([sys.stdin], [], [], 0.1)[0]:
                    ch = sys.stdin.read(1)
                    if ch == " ":
                        proc.terminate()
                        try:
                            proc.wait(timeout=1)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        return True
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        return False

    def read_key() -> str:
        """Read a single keypress."""
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            ch = sys.stdin.read(1)
            return ch
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

    def prompt_action(_voice: str = "", _speaker: str = "", _is_kokoro: bool = False) -> str:
        """Prompt for next action. Returns 'next', 'keep', 'replay', 'quit'."""
        print()
        print("[Enter] Next  [k] Keep  [r] Replay  [q] Quit")
        while True:
            key = read_key()
            if key in ("\r", "\n", ""):
                return "next"
            if key in ("k", "K"):
                return "keep"
            if key in ("r", "R"):
                return "replay"
            if key in ("q", "Q"):
                return "quit"

    def save_persona(name: str, voice: str, speaker: str = "", is_kokoro: bool = False, mlx_repo: str = "") -> None:
        """Save a voice as a named persona."""
        config = load_raw_config()
        personas = config.get("personas", {})
        if mlx_repo:
            from claude_code_tts.mlx_catalog import default_lang_for
            personas[name] = {
                "description": f"Audition - mlx {mlx_repo} {voice}",
                "voice_mlx": mlx_repo,
                "speaker_mlx": voice,
                "speed": speed,
                "speed_method": method,
                "max_chars": 10000,
                "ai_type": "claude",
            }
            lang = default_lang_for(mlx_repo, voice)
            if lang:
                personas[name]["lang_mlx"] = lang
        elif is_kokoro:
            personas[name] = {
                "description": f"Audition - Kokoro {voice}",
                "voice_kokoro": voice,
                "speed": speed,
                "speed_method": "playback",
                "max_chars": 10000,
                "ai_type": "claude",
            }
        elif speaker:
            personas[name] = {
                "description": f"Audition - {voice} speaker {speaker}",
                "voice": voice,
                "speaker": int(speaker),
                "speed": speed,
                "speed_method": method,
                "max_chars": 10000,
                "ai_type": "claude",
            }
        else:
            personas[name] = {
                "description": f"Audition - {voice}",
                "voice": voice,
                "speed": speed,
                "speed_method": method,
                "max_chars": 10000,
                "ai_type": "claude",
            }
        config["personas"] = personas
        save_raw_config(config)
        print(f"Saved persona: {name}")

    def kokoro_audition_sequence(voice: str) -> None:
        """Full Kokoro audition: intro at 1x, text at 1x, text at 2x, outro at 1x."""
        display = _kokoro_display_name(voice)

        intro = f"Hi there, my name is {display}, and I'm auditioning for the role of your AI assistant today."
        outro = f"That was me, {display}. Thanks for listening."

        for label, clip_text, clip_speed in [
            ("1x intro", intro, 1.0),
            ("1x text", text, 1.0),
            ("2x text", text, 2.0),
            ("1x outro", outro, 1.0),
        ]:
            print(f"  [{label}]")
            if use_queue:
                queue_speak(clip_text, voice_kokoro=voice)
            else:
                wav = generate_speech(
                    clip_text,
                    voice_kokoro=voice,
                    output_path=temp_file,
                )
                if wav:
                    proc = play_clip(wav, clip_speed)
                    skipped = wait_with_skip(proc)
                    if skipped:
                        print("  (skipped)")

    print()
    print("========================================")
    print("    TTS Broadway Auditions")
    print("========================================")
    print()
    print(f"Speed: {speed}x ({method})")
    if use_queue:
        print("Playback: daemon queue")
    print(f"Text: \"{text[:50]}...\"")
    print()

    blend_arg = getattr(args, "blend", None)
    if blend_arg:
        # Interactive voice blending mode
        if not shutil.which("swift-kokoro"):
            print("swift-kokoro not found")
            sys.exit(1)

        voices = [v.strip() for v in blend_arg.split(",")]
        if len(voices) < 2:
            print("Blend requires 2 voices (e.g., --blend am_adam,af_heart)")
            sys.exit(1)

        v1, v2 = voices[0], voices[1]
        name1 = _kokoro_display_name(v1)
        name2 = _kokoro_display_name(v2)

        print(f"Mixing: {name1} ({v1}) + {name2} ({v2})")
        print()

        # Play each voice solo first
        for label, voice in [("Solo: " + name1, v1), ("Solo: " + name2, v2)]:
            print(f"--- {label} ---")
            print("  [Enter] Play  [s] Skip")
            key = read_key()
            if key in ("s", "S"):
                print("  Skipped")
            elif use_queue:
                queue_speak(text, voice_kokoro=voice)
            else:
                wav = generate_speech(
                    text, voice_kokoro=voice, output_path=temp_file,
                )
                if wav:
                    proc = play_clip(wav, speed)
                    wait_with_skip(proc)
            print()

        # Sweep blend ratios
        print("========================================")
        print("    Blend Ratios")
        print("========================================")
        print()

        ratios = [(80, 20), (60, 40), (50, 50), (40, 60), (20, 80)]
        for w1, w2 in ratios:
            blend_spec = f"{v1}:{w1},{v2}:{w2}"
            print(f">>> {name1} {w1}% + {name2} {w2}% <<<")
            print("  [Enter] Play  [s] Skip  [q] Quit")
            key = read_key()
            if key in ("s", "S"):
                print("  Skipped")
                continue
            if key in ("q", "Q"):
                break

            if use_queue:
                queue_speak(text, voice_kokoro_blend=blend_spec)
            else:
                wav = generate_speech(
                    text, voice_kokoro_blend=blend_spec, output_path=temp_file,
                )
                if wav:
                    proc = play_clip(wav, speed)
                    wait_with_skip(proc)

            print()
            print("  [Enter] Next  [k] Keep  [r] Replay  [q] Quit")
            while True:
                key = read_key()
                if key in ("\r", "\n", ""):
                    break
                if key in ("k", "K"):
                    print("  Save as persona name (Enter to skip): ", end="", flush=True)
                    fd = sys.stdin.fileno()
                    old = termios.tcgetattr(fd)
                    termios.tcsetattr(fd, termios.TCSADRAIN, old)
                    pname = input()
                    if pname:
                        config = load_raw_config()
                        personas = config.get("personas", {})
                        personas[pname] = {
                            "description": f"Blend: {blend_spec}",
                            "voice_kokoro_blend": blend_spec,
                            "speed": speed,
                            "speed_method": "playback",
                            "max_chars": 10000,
                            "ai_type": "claude",
                        }
                        config["personas"] = personas
                        save_raw_config(config)
                        print(f"  Saved persona: {pname}")
                    break
                if key in ("r", "R"):
                    if use_queue:
                        queue_speak(text, voice_kokoro_blend=blend_spec)
                    else:
                        wav = generate_speech(
                            text, voice_kokoro_blend=blend_spec, output_path=temp_file,
                        )
                        if wav:
                            proc = play_clip(wav, speed)
                            wait_with_skip(proc)
                if key in ("q", "Q"):
                    print()
                    print("Blend auditions complete!")
                    return
            print()

        print("Blend auditions complete!")
        return

    if use_queue and not (getattr(args, "kokoro", False) or blend_arg):
        print("Note: --queue only supported with Kokoro voices (--kokoro or --blend)")
        print("Falling back to direct playback.")
        print()
        use_queue = False

    mlx_arg = getattr(args, "mlx", None)
    if mlx_arg:
        # mlx-audio voice presets: every named voice of a catalog model, in order,
        # each in its own language (Kokoro's bm_george speaks British English).
        from claude_code_tts.config import MLX_VENV_DIR
        from claude_code_tts.mlx_catalog import default_lang_for, resolve_model, voices_for

        if not (MLX_VENV_DIR / "bin" / "python").is_file():
            print("mlx backend not enabled (run: claude-tts-install --enable-mlx)")
            sys.exit(1)
        repo = resolve_model(mlx_arg)
        voices = voices_for(mlx_arg)
        if not voices:
            print(f"No named voices known for {repo}; try: claude-tts speak --voice-mlx {mlx_arg} \"hello\"")
            sys.exit(1)
        voice_filter = getattr(args, "filter", None)
        if voice_filter:
            prefixes = [p.strip() for p in voice_filter.split(",")]
            voices = [v for v in voices if any(v.startswith(p) for p in prefixes)]
            if not voices:
                print(f"No voices matching filter: {voice_filter}")
                sys.exit(1)
        print(f"Model: {repo}")
        print(f"Found {len(voices)} voices" + (f" (filter: {voice_filter})" if voice_filter else ""))
        print("Press Enter to begin (the first clip loads the model)...")
        input()

        def mlx_clip(voice: str) -> None:
            wav = generate_speech(
                text,
                voice_mlx=repo,
                speaker_mlx=voice,
                lang_mlx=default_lang_for(mlx_arg, voice),
                speed=speed,
                speed_method=method,
                output_path=temp_file,
            )
            if wav:
                proc = play_clip(wav, speed if method == "playback" else 1.0)
                if wait_with_skip(proc):
                    print("  (skipped)")
            else:
                print(f"  {_explain_speech_failure()}")

        for i, voice in enumerate(voices):
            print()
            print(f">>> {_kokoro_display_name(voice)} ({voice}) [{len(voices) - i} remaining] <<<")
            print("  [Enter] Play  [s] Skip  [q] Quit")
            key = read_key()
            if key in ("s", "S"):
                print("  Skipped")
                continue
            if key in ("q", "Q"):
                break
            mlx_clip(voice)
            action = prompt_action(voice)
            while action == "replay":
                mlx_clip(voice)
                action = prompt_action(voice)
            if action == "keep":
                print("  Save as persona name (Enter to skip): ", end="", flush=True)
                name = input()
                if name:
                    save_persona(name, voice, mlx_repo=repo)
            elif action == "quit":
                break
        print()
        print("Auditions complete!")
        return

    if getattr(args, "kokoro", False):
        # Kokoro voice auditions
        if not shutil.which("swift-kokoro"):
            print("swift-kokoro not found")
            sys.exit(1)

        try:
            result = subprocess.run(
                ["swift-kokoro", "--list-voices"],
                capture_output=True, text=True, timeout=10,
            )
            voices = [v.strip() for v in result.stdout.strip().split("\n") if v.strip()]
        except (subprocess.TimeoutExpired, OSError):
            print("Failed to list Kokoro voices")
            sys.exit(1)

        if not voices:
            print("No Kokoro voices found")
            sys.exit(1)

        # Apply --filter if specified (comma-separated prefixes)
        kokoro_filter = getattr(args, "filter", None)
        if kokoro_filter:
            prefixes = [p.strip() for p in kokoro_filter.split(",")]
            voices = [v for v in voices if any(v.startswith(p) for p in prefixes)]
            if not voices:
                print(f"No voices matching filter: {kokoro_filter}")
                sys.exit(1)
            print(f"Found {len(voices)} Kokoro voices (filter: {kokoro_filter})")
        else:
            print(f"Found {len(voices)} Kokoro voices")
        print("Press Enter to begin...")
        input()

        for i, voice in enumerate(voices):
            remaining = len(voices) - i
            raw = voice.split("_", 1)[1] if "_" in voice else voice
            display = " ".join(w.capitalize() for w in raw.replace("_", " ").split())
            print()
            print(f">>> {display} ({voice}) [{remaining} remaining] <<<")
            print("  [Enter] Play  [s] Skip  [q] Quit")
            key = read_key()
            if key in ("s", "S"):
                print("  Skipped")
                continue
            if key in ("q", "Q"):
                break

            kokoro_audition_sequence(voice)
            action = prompt_action(voice, _is_kokoro=True)
            if action == "keep":
                print("  Save as persona name (Enter to skip): ", end="", flush=True)
                # Restore normal terminal for line input
                fd = sys.stdin.fileno()
                old = termios.tcgetattr(fd)
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
                name = input()
                if name:
                    save_persona(name, voice, "", True)
            elif action == "replay":
                kokoro_audition_sequence(voice)
            elif action == "quit":
                break

    elif getattr(args, "voice", None):
        # Audition speakers within a model
        voice = args.voice
        voice_path = VOICES_DIR / f"{voice}.onnx"
        if not voice_path.exists():
            print(f"Voice not found: {voice}")
            sys.exit(1)

        voice_json = voice_path.with_suffix(".onnx.json")
        num_speakers = 1
        if voice_json.exists():
            try:
                meta = json.loads(voice_json.read_text())
                num_speakers = meta.get("num_speakers", 1)
            except (json.JSONDecodeError, OSError):
                pass

        range_arg = getattr(args, "range", None)
        if range_arg and "-" in range_arg:
            lo, hi = range_arg.split("-", 1)
            lo_i = max(0, int(lo))
            hi_i = min(num_speakers - 1, int(hi))
            speakers = list(range(lo_i, hi_i + 1))
        else:
            num = getattr(args, "speakers", None) or 10
            speakers = [random.randint(0, num_speakers - 1) for _ in range(num)]

        print(f"Model: {voice} ({num_speakers} speakers)")
        print(f"Auditioning {len(speakers)} speakers...")
        print("Press Enter to begin...")
        input()

        for spk in speakers:
            print()
            print(f">>> Speaker #{spk} <<<")
            if use_queue:
                queue_speak(text, voice_piper=voice, speaker=spk)
            else:
                wav = generate_speech(
                    text,
                    voice_path=voice_path,
                    speed=speed,
                    speed_method=method,
                    speaker=spk,
                    output_path=temp_file,
                )
                if wav:
                    proc = play_clip(wav, speed if method == "playback" else 1.0)
                    wait_with_skip(proc)

            action = prompt_action(voice, str(spk))
            if action == "keep":
                print("  Save as persona name (Enter to skip): ", end="", flush=True)
                name = input()
                if name:
                    save_persona(name, voice, str(spk))
            elif action == "replay":
                if use_queue:
                    queue_speak(text, voice_piper=voice, speaker=spk)
                else:
                    wav = generate_speech(
                        text,
                        voice_path=voice_path,
                        speed=speed,
                        speed_method=method,
                        speaker=spk,
                        output_path=temp_file,
                    )
                    if wav:
                        proc = play_clip(wav, speed if method == "playback" else 1.0)
                        wait_with_skip(proc)
            elif action == "quit":
                break

    else:
        # Audition all installed Piper voices
        if not VOICES_DIR.is_dir():
            print(f"No voices directory: {VOICES_DIR}")
            sys.exit(1)

        voices = sorted(f.stem for f in VOICES_DIR.glob("*.onnx"))
        if not voices:
            print("No voices installed")
            sys.exit(1)

        print(f"Found {len(voices)} voices")
        print("Press Enter to begin...")
        input()

        for voice in voices:
            print()
            print(f">>> {voice} <<<")
            if use_queue:
                queue_speak(text, voice_piper=voice)
            else:
                wav = generate_speech(
                    text,
                    voice_path=VOICES_DIR / f"{voice}.onnx",
                    speed=speed,
                    speed_method=method,
                    output_path=temp_file,
                )
                if wav:
                    proc = play_clip(wav, speed if method == "playback" else 1.0)
                    wait_with_skip(proc)

            action = prompt_action(voice)
            if action == "keep":
                print("  Save as persona name (Enter to skip): ", end="", flush=True)
                name = input()
                if name:
                    save_persona(name, voice)
            elif action == "replay":
                if use_queue:
                    queue_speak(text, voice_piper=voice)
                else:
                    wav = generate_speech(
                        text,
                        voice_path=VOICES_DIR / f"{voice}.onnx",
                        speed=speed,
                        speed_method=method,
                        output_path=temp_file,
                    )
                    if wav:
                        proc = play_clip(wav, speed if method == "playback" else 1.0)
                        wait_with_skip(proc)
            elif action == "quit":
                break

    print()
    print("Auditions complete!")


def cmd_daemon(args: argparse.Namespace) -> None:
    """Manage the TTS daemon."""
    from claude_code_tts.daemon import (
        daemon_restart,
        install_service,
        is_daemon_running,
        print_log_stats,
        run_foreground,
        show_logs,
        start_daemon,
        stop_daemon,
        write_control_message,
    )
    from claude_code_tts.daemon import (
        daemon_status as _daemon_status,
    )

    dc = getattr(args, "daemon_command", None)
    lockpick = getattr(args, "lockpick", False)

    # Exit 1 when the thing asked for did not happen, so a caller (scripts/up.py, a service
    # manager) can tell; `start` next to a running daemon is the state asked for and exits 0.
    if dc == "start":
        running, _ = is_daemon_running()
        if not start_daemon(lockpick=lockpick) and not running:
            sys.exit(1)
    elif dc == "stop":
        if not stop_daemon():
            sys.exit(1)
    elif dc == "restart":
        if not daemon_restart(lockpick=lockpick):
            sys.exit(1)
    elif dc == "status":
        _daemon_status()
    elif dc == "logs":
        show_logs(follow=getattr(args, "follow", False))
    elif dc == "stats":
        print_log_stats()
    elif dc == "install":
        install_service()
    elif dc == "install-service":
        from claude_code_tts.daemon_service import install_launchagent

        # 0 only when the daemon is up; 1 refused or not up; 2 not macOS (usage). Nothing runs on --dry-run.
        sys.exit(
            install_launchagent(
                dry_run=getattr(args, "dry_run", False), force=getattr(args, "force", False)
            )
        )
    elif dc == "foreground":
        # A refusal is exit 1, so launchd (KeepAlive SuccessfulExit false) tries again.
        if not run_foreground(lockpick=lockpick):
            sys.exit(1)
    elif dc == "control":
        qf = write_control_message(
            text=getattr(args, "text", ""),
            pre_action=getattr(args, "pre_action", None),
            post_action=getattr(args, "post_action", None),
        )
        print(f"Control message written: {qf.name}")
    else:
        print("Usage: claude-tts daemon <start|stop|restart|status|logs|stats|install|install-service|foreground>")
        sys.exit(1)


def cmd_release(args: argparse.Namespace) -> None:
    """Create a release."""
    from claude_code_tts.release import main as release_main

    release_args = []
    if args.check:
        release_args.append("--check")
    if args.dry_run:
        release_args.append("--dry-run")
    if args.no_wait:
        release_args.append("--no-wait")
    if args.wait_ci:
        release_args.append("--wait-ci")
    if args.notes:
        release_args += ["--notes", args.notes]
    release_main(release_args)


def cmd_handy(args: argparse.Namespace) -> None:
    """Manage the Handy voice analyzer."""
    from claude_code_tts.handy import (
        ANALYSIS_DB,
        HANDY_RECORDINGS_DIR,
        HandyWatcher,
        analyze_all_recordings,
        analyze_recording,
        get_recent_analysis,
        summarize_tone,
    )

    subcmd = getattr(args, "handy_command", None)

    if subcmd == "watch":
        watcher = HandyWatcher()
        try:
            watcher.run()
        except KeyboardInterrupt:
            watcher.stop()

    elif subcmd == "analyze":
        target = getattr(args, "path", None)
        if target:
            target_path = Path(target)
            if not target_path.exists():
                print(f"File not found: {target_path}")
                sys.exit(1)
            result = analyze_recording(target_path)
            if result:
                f = result.features
                tone = summarize_tone(f)
                print(f"File:           {result.file_name}")
                print(f"Duration:       {f.duration_seconds}s")
                print(f"Energy:         {f.rms_energy:.4f} ({f.energy_label})")
                print(f"Pitch:          {f.pitch_mean_hz:.1f} Hz (range: {f.pitch_range_hz:.1f} Hz)")
                print(f"Speaking rate:  {f.speaking_rate_wps:.2f} wps ({f.pace_label})")
                print(f"Pauses:         {f.pause_count} ({f.pause_total_seconds:.1f}s, {f.pause_ratio:.1%})")
                print(f"Expressiveness: {f.expressiveness_label}")
                print(f"Tone:           {tone}")
                if result.transcript:
                    print(f"Transcript:     {result.transcript[:120]}...")
            else:
                print("Analysis failed")
                sys.exit(1)
        else:
            # Analyze all unprocessed recordings
            results = analyze_all_recordings()
            if results:
                for r in results:
                    tone = summarize_tone(r.features)
                    print(f"  {r.file_name}: {tone}")
                print(f"\nAnalyzed {len(results)} new recording(s)")
            else:
                print("No new recordings to analyze")

    elif subcmd == "recent":
        max_age = getattr(args, "age", 60.0)
        result = get_recent_analysis(max_age_seconds=max_age)
        if result:
            f = result.features
            tone = summarize_tone(f)
            print(f"Tone: {tone}")
            print(f"Pitch: {f.pitch_mean_hz:.1f} Hz | Energy: {f.energy_label} | "
                  f"Rate: {f.speaking_rate_wps:.1f} wps | Pauses: {f.pause_count}")
            if result.transcript:
                print(f"Said: \"{result.transcript[:120]}...\"")
        else:
            print(f"No analysis within the last {max_age}s")

    elif subcmd == "tone-context":
        # Called by UserPromptSubmit hook to inject tone into Claude's context.
        # Works like a mutating webhook: matches Handy transcripts to segments
        # in the user's message and injects per-segment tone metadata.
        # Falls back to aggregated tone if no message text available.
        from claude_code_tts.handy import get_aggregated_tone
        from claude_code_tts.voice_context import enrich_message
        max_age = getattr(args, "age", 120.0)

        # Try to read the user's message from stdin (hook passes it)
        message = ""
        if not sys.stdin.isatty():
            try:
                import json as _json
                hook_data = _json.load(sys.stdin)
                # UserPromptSubmit carries the typed or dictated text as top-level "prompt"
                message = hook_data.get("prompt", "") or ""
            except (ValueError, AttributeError):
                pass

        if message:
            context = enrich_message(message, max_age_seconds=max_age)
            if context:
                print(context)
        else:
            # Fallback: no message text, use aggregated tone
            agg_tone = get_aggregated_tone(max_age_seconds=max_age)
            if agg_tone:
                print(f"[Voice context: JMO is {agg_tone}]")

    elif subcmd == "status":
        print(f"Recordings dir: {HANDY_RECORDINGS_DIR}")
        print(f"Analysis DB:    {ANALYSIS_DB}")
        if HANDY_RECORDINGS_DIR.exists():
            wavs = list(HANDY_RECORDINGS_DIR.glob("*.wav"))
            print(f"Recordings:     {len(wavs)}")
        else:
            print("Recordings:     (directory not found)")
        if ANALYSIS_DB.exists():
            import sqlite3
            conn = sqlite3.connect(str(ANALYSIS_DB))
            count = conn.execute("SELECT COUNT(*) FROM voice_analysis").fetchone()[0]
            conn.close()
            print(f"Analyzed:       {count}")
        else:
            print("Analyzed:       (no database yet)")

    else:
        print("Usage: claude-tts handy <watch|analyze|recent|status>")
        print()
        print("Commands:")
        print("  watch    Watch for new recordings and analyze in real-time")
        print("  analyze  Analyze all unprocessed recordings (or a specific file)")
        print("  recent   Show the most recent voice tone analysis")
        print("  status   Show Handy analyzer status")


def _stub(args: argparse.Namespace) -> None:
    """Placeholder for commands not yet implemented."""
    print(f"claude-tts {args.command}: not yet implemented")
    sys.exit(0)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    """Main entry point for the claude-tts CLI."""
    parser = argparse.ArgumentParser(
        prog="claude-tts",
        description="Text-to-speech for Claude Code",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command")

    # --- status ---
    p = subparsers.add_parser("status", help="Show TTS status for this session")
    p.set_defaults(func=cmd_status)

    # --- meeting ---
    p = subparsers.add_parser(
        "meeting", help="Which apps have the microphone and whether the meeting hold would hold for them; reads only"
    )
    p.add_argument("--seconds", type=float, default=0.0, help="keep polling this long (default: one poll)")
    p.add_argument("--every", type=float, default=2.0, help="seconds between polls (default 2, the daemon's)")
    p.set_defaults(func=cmd_meeting)

    # --- config ---
    p = subparsers.add_parser("config", help="Every stored config key next to the shipped default; CHANGED marks the ones that differ")
    p.add_argument("--changed", action="store_true", help="Only keys that differ from, or are missing on either side of, the shipped default")
    p.add_argument("--json", action="store_true", help="Machine-readable rows")
    p.set_defaults(func=cmd_config)

    # --- mute ---
    p = subparsers.add_parser("mute", help="Mute TTS for this session")
    who = p.add_mutually_exclusive_group()
    who.add_argument("--all", action="store_true", help="Mute all sessions globally")
    who.add_argument("--room", metavar="ROOM",
                     help="Turn one room off: its sessions muted and off a hold's let-through list (as `voice off`)")
    who.add_argument("--here", action="store_true", help="Mute this Claude session only, not its room")
    who.add_argument("--session", metavar="ID", help="Mute the Claude session with this id only, not its room")
    p.set_defaults(func=cmd_mute)

    # --- voice ---
    p = subparsers.add_parser(
        "voice", help="A room's one voice switch: show it, or turn it on (heard, through a person's hold) or off"
    )
    p.add_argument("action", nargs="?", choices=["show", "on", "off"], default="show")
    p.add_argument("--room", metavar="ROOM", help="The room (tts, or alice--claude--claude-code-tts); default this session's")
    p.add_argument("--json", action="store_true",
                   help="The switch, heard or not, every reason, every session (the shape of GET /voice, docs/http-bridge.md)")
    p.set_defaults(func=cmd_voice)

    # --- voices ---
    p = subparsers.add_parser("voices", help="Every provider's voices: installed, available, who uses them, how to hear one")
    p.add_argument("--clashes", action="store_true",
                   help="Only the voices two or more personas share (same engine and speaker), with the sessions on each; exit 1 when there is one")
    p.add_argument("--rooms", action="store_true",
                   help="One TSV row per session: session, kind, name, persona, from, voice, placeholder, shares; read-only, columns stable (docs/voice-card.md)")
    p.set_defaults(func=cmd_voices)

    # --- unmute ---
    p = subparsers.add_parser("unmute", help="Unmute TTS for this session")
    who = p.add_mutually_exclusive_group()
    who.add_argument("--all", action="store_true", help="Unmute every session and make new sessions speak by default")
    who.add_argument("--room", metavar="ROOM",
                     help="Turn one room on: its sessions unmuted and let through a person's hold (as `voice on`)")
    who.add_argument("--here", action="store_true", help="Take back this Claude session's own mute")
    who.add_argument("--session", metavar="ID", help="Take back the own mute of the Claude session with this id")
    p.set_defaults(func=cmd_unmute)

    # --- speed ---
    p = subparsers.add_parser("speed", help="Show or set speech speed")
    p.add_argument("value", nargs="?", help="Speed value (0.5-4.0) or 'reset'")
    p.add_argument("--default", action="store_true",
                   help="Set the persona's speed (what every session inherits) instead of this session's override")
    p.add_argument("--all", action="store_true", help="With --default: every persona, not just this session's")
    p.set_defaults(func=cmd_speed)

    p = subparsers.add_parser("name", help="Show or set the name this session says for itself on a speaker change")
    p.add_argument("name", nargs="?", help="The name, or 'reset' to say Friend again")
    who = p.add_mutually_exclusive_group()
    who.add_argument("--here", action="store_true", help="Name this Claude session only, not the room")
    who.add_argument("--session", metavar="ID", help="Name the Claude session with this id only, not the room")
    p.set_defaults(func=cmd_name)

    # --- pronounce ---
    p = subparsers.add_parser("pronounce", help="Show or set how a word is said, for every voice (config key pronounce)")
    p.add_argument("word", nargs="?", help="The word as it is written; with no SAID, shows how it is said")
    p.add_argument("said", nargs="?", help="How it is said, e.g. relocatable")
    p.add_argument("--remove", action="store_true", help="Remove WORD from the list")
    p.set_defaults(func=cmd_pronounce)

    # --- persona ---
    p = subparsers.add_parser(
        "persona",
        help="Show, set, add or remove voice personas",
        epilog="Examples: persona add house-geordi --voice en_GB-alan-medium --speed 2.0 --project;  "
        "persona add wayland --voice en_GB-vctk-medium --speaker 12 --project;  persona remove old-name",
    )
    p.add_argument("name", nargs="?", help="Persona name, 'reset', 'add' or 'remove'")
    p.add_argument("target", nargs="?", help="With add or remove: the persona to add or remove")
    p.add_argument("--project", action="store_true", help="Set as project-level persona")
    p.add_argument("--session", action="store_true", help="Set as session-level persona (default)")
    p.add_argument("--voice", metavar="MODEL", help="add: Piper voice model, e.g. en_GB-alan-medium")
    p.add_argument("--kokoro", metavar="VOICE", help="add: Kokoro voice for swift-kokoro, e.g. af_heart")
    p.add_argument("--sherpa", metavar="MODEL", help="add: sherpa-onnx model dir name under ~/.claude-tts/sherpa-models")
    p.add_argument("--speaker", type=int, help="add: speaker id in a multi-speaker model, the --sherpa one or else the Piper --voice")
    p.add_argument("--mlx", metavar="MODEL", help="add: mlx-audio model, a catalog id (kokoro) or Hugging Face repo")
    p.add_argument("--mlx-voice", metavar="NAME", help="add: voice preset for the mlx model, e.g. af_heart")
    p.add_argument("--mlx-lang", metavar="CODE", help="add: language code for the mlx model, e.g. a (Kokoro American)")
    p.add_argument("--speed", type=float, help="add: speed 0.5-4.0 (default 2.0)")
    p.add_argument("--speed-method", choices=["playback", "length_scale"], help="add: how speed is applied (default playback)")
    p.add_argument("--description", help="add: one line about the voice")
    p.add_argument("--max-chars", type=int, help="add: longest text spoken whole (default 10000)")
    p.add_argument("--force", action="store_true", help="add: overwrite an existing persona; remove: clear projects that use it")
    p.set_defaults(func=cmd_persona)

    # --- mode ---
    p = subparsers.add_parser("mode", help="Show or set TTS mode (direct/queue)")
    p.add_argument("value", nargs="?", choices=["direct", "queue"], help="Mode to set")
    p.set_defaults(func=cmd_mode)

    # --- daemon ---
    p = subparsers.add_parser("daemon", help="Manage the TTS daemon")
    daemon_sub = p.add_subparsers(dest="daemon_command")
    ds = daemon_sub.add_parser("start", help="Start the daemon")
    ds.add_argument("--lockpick", action="store_true", help="Force start even if locked")
    ds.set_defaults(func=cmd_daemon)
    daemon_sub.add_parser("stop", help="Stop the daemon").set_defaults(func=cmd_daemon)
    ds = daemon_sub.add_parser("restart", help="Restart the daemon")
    ds.add_argument("--lockpick", action="store_true", help="Force start even if locked")
    ds.set_defaults(func=cmd_daemon)
    daemon_sub.add_parser("status", help="Show daemon status").set_defaults(func=cmd_daemon)
    ds = daemon_sub.add_parser("logs", help="Show daemon logs")
    ds.add_argument("--follow", "-f", action="store_true", help="Follow log output")
    ds.set_defaults(func=cmd_daemon)
    daemon_sub.add_parser(
        "stats", help="Digest of the daemon log: messages, first-audio latency, pauses, noise"
    ).set_defaults(func=cmd_daemon)
    daemon_sub.add_parser("install", help="Install system service").set_defaults(func=cmd_daemon)
    ds = daemon_sub.add_parser(
        "install-service",
        help="Write and start the daemon's LaunchAgent from the installed package (macOS); exit 0 when up",
    )
    ds.add_argument(
        "--dry-run",
        action="store_true",
        help="Print every path, command and the rendered plist; write and run nothing",
    )
    ds.add_argument("--force", action="store_true", help="Replace a LaunchAgent plist whose content differs")
    ds.set_defaults(func=cmd_daemon)
    ds = daemon_sub.add_parser("foreground", help="Run daemon in foreground")
    ds.add_argument("--lockpick", action="store_true", help="Force start even if locked")
    ds.set_defaults(func=cmd_daemon)
    ds = daemon_sub.add_parser("control", help="Send control message to daemon")
    ds.add_argument("--text", "-t", default="", help="Text to speak")
    ds.add_argument("--pre-action", default=None, help="Action before speech")
    ds.add_argument("--post-action", default=None, help="Action after speech")
    ds.set_defaults(func=cmd_daemon)
    p.set_defaults(func=cmd_daemon)

    # --- speak ---
    p = subparsers.add_parser("bridge", help="Loopback HTTP bridge for browser pages")
    bridge_sub = p.add_subparsers(dest="bridge_command")
    bridge_sub.add_parser("status", help="Show bridge settings").set_defaults(func=cmd_bridge)
    bridge_sub.add_parser("token", help="Print the bearer token").set_defaults(func=cmd_bridge)
    bs = bridge_sub.add_parser("enable", help="Enable the bridge (daemon restart applies it)")
    bs.add_argument("--port", type=int, help="Listen port (default 7457)")
    bs.set_defaults(func=cmd_bridge)
    bridge_sub.add_parser("disable", help="Disable the bridge").set_defaults(func=cmd_bridge)
    bs = bridge_sub.add_parser("allow-origin", help="Allow a browser origin (CORS)")
    bs.add_argument("origin", help="e.g. https://example.com")
    bs.set_defaults(func=cmd_bridge)
    p.set_defaults(func=cmd_bridge)

    p = subparsers.add_parser("speak", help="Speak text (standalone or from hook)")
    p.add_argument("text", nargs="?", help="Text to speak")
    p.add_argument("--voice", help="Piper voice model name")
    p.add_argument("--speed", type=float, help="Speech speed")
    p.add_argument("--speaker", type=int, help="Speaker ID for multi-speaker models")
    p.add_argument("--random", action="store_true", help="Random speaker from model")
    p.add_argument("--voice-sherpa", dest="voice_sherpa",
                   help="Sherpa-onnx model id (a directory name under ~/.claude-tts/sherpa-models/)")
    p.add_argument("--speaker-sherpa", dest="speaker_sherpa", type=int, default=-1,
                   help="Speaker ID for multi-speaker sherpa models (-1 = model default)")
    p.add_argument("--voice-mlx", dest="voice_mlx",
                   help="mlx-audio model: a catalog id (kokoro) or Hugging Face repo; needs --enable-mlx")
    p.add_argument("--speaker-mlx", dest="speaker_mlx", default="",
                   help="Voice preset for the mlx model, e.g. af_heart (catalog default when omitted)")
    p.add_argument("--lang-mlx", dest="lang_mlx", default="",
                   help="Language code for the mlx model, e.g. a for Kokoro American English")
    p.add_argument("--from-file", metavar="PATH", help="Read and speak a file (zero context tokens)")
    p.add_argument("--preview", action="store_true", help="Show filtered text without speaking (use with --from-file)")
    p.add_argument("--reader", action="store_true", help="Side-by-side view: original | spoken (use with --from-file)")
    p.add_argument("--from-hook", action="store_true", help="Read hook JSON from stdin")
    p.add_argument("--hook-type", choices=["stop", "post_tool_use"], help="Hook type")
    p.set_defaults(func=cmd_speak)

    # --- supersede ---
    p = subparsers.add_parser(
        "supersede", help="Drop this session's queued speech that has not started (UserPromptSubmit hook)"
    )
    p.add_argument("--from-hook", action="store_true", help="Read UserPromptSubmit hook JSON from stdin")
    p.add_argument("--deferred", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_supersede)

    # --- audition ---
    p = subparsers.add_parser("audition", help="Audition voices interactively")
    p.add_argument("--voice", help="Specific voice to audition")
    p.add_argument("--speakers", type=int, help="Number of speakers to try")
    p.add_argument("--kokoro", action="store_true", help="Audition Kokoro voices (swift-kokoro)")
    p.add_argument("--mlx", metavar="MODEL", help="Audition an mlx-audio model's named voices, e.g. kokoro or kitten-nano")
    p.add_argument("--blend", help="Blend two Kokoro voices (e.g., am_adam,af_heart)")
    p.add_argument("--filter", help="Filter Kokoro or mlx voices by prefix (e.g., am_,bf_)")
    p.add_argument("--text", help="Custom audition text")
    p.add_argument("--range", help="Speaker ID range (e.g., 0-50)")
    p.add_argument("--queue", action="store_true", help="Play through daemon queue")
    p.add_argument("--speed", type=float, help="Audition speed")
    p.set_defaults(func=cmd_audition)

    # --- cleanup ---
    p = subparsers.add_parser("cleanup", help="Remove stale session entries")
    p.add_argument("--dry-run", action="store_true", help="Show what would be removed")
    p.set_defaults(func=cmd_cleanup)

    # --- sounds ---
    p = subparsers.add_parser("sounds", help="Toggle or configure notification sounds")
    p.add_argument("action", nargs="?", choices=["on", "off", "test"], help="Action")
    p.set_defaults(func=cmd_sounds)

    # --- intermediate ---
    p = subparsers.add_parser("intermediate", help="Toggle intermediate speech")
    p.add_argument("action", nargs="?", choices=["on", "off"], help="on or off")
    p.set_defaults(func=cmd_intermediate)

    # --- discover ---
    p = subparsers.add_parser("discover", help="Auto-suggest persona based on repo context")
    p.set_defaults(func=cmd_discover)

    # --- personas ---
    p = subparsers.add_parser(
        "personas",
        help="Guide for sibling Claude sessions: pick a voice that fits you",
    )
    p.add_argument(
        "--include-random",
        action="store_true",
        help="Include auto-generated random-* personas (hidden by default)",
    )
    p.set_defaults(func=cmd_personas)

    # --- sherpa ---
    p = subparsers.add_parser("sherpa", help="Manage sherpa-onnx TTS backend models")
    sherpa_sub = p.add_subparsers(dest="sherpa_command")
    sherpa_sub.add_parser("list", help="List installed sherpa models").set_defaults(func=cmd_sherpa)
    sherpa_sub.add_parser(
        "list-available",
        help="List the curated, supply-chain-verified models you can install",
    ).set_defaults(func=cmd_sherpa)
    sp_install = sherpa_sub.add_parser(
        "install",
        help="Download, verify, and extract a curated sherpa model",
    )
    sp_install.add_argument("model_id", nargs="?", help="Catalog id to install")
    sp_install.add_argument(
        "--yes", "-y", action="store_true",
        help="Assume yes to confirmation prompt (for non-interactive use)",
    )
    sp_install.set_defaults(func=cmd_sherpa)
    p.set_defaults(func=cmd_sherpa)

    # --- mlx ---
    p = subparsers.add_parser("mlx", help="Manage the mlx-audio TTS backend (Apple silicon)")
    mlx_sub = p.add_subparsers(dest="mlx_command")
    mlx_sub.add_parser("status", help="Platform, venv, cached models and personas on mlx").set_defaults(func=cmd_mlx)
    mlx_sub.add_parser("list-available", help="Curated models with their licenses").set_defaults(func=cmd_mlx)
    mp = mlx_sub.add_parser("pull", help="Download a model into the Hugging Face cache ahead of use")
    mp.add_argument("model_id", nargs="?", help="Catalog id (kokoro) or Hugging Face repo")
    mp.add_argument("--force", action="store_true", help="Fetch again even when cached")
    mp.set_defaults(func=cmd_mlx)
    p.set_defaults(func=cmd_mlx)

    # --- random ---
    p = subparsers.add_parser("random", help="Generate a random TTS persona")
    p.add_argument("--preview", action="store_true", help="Preview without applying")
    p.set_defaults(func=cmd_random)

    # --- test ---
    p = subparsers.add_parser("test", help="Test TTS with sample text")
    p.add_argument("--quick", action="store_true", help="Short test")
    p.add_argument("--table", action="store_true", help="Table reading test")
    p.set_defaults(func=cmd_test)

    # --- pause ---
    p = subparsers.add_parser("pause", help="Toggle pause/resume")
    p.set_defaults(func=cmd_pause)

    # --- hold / kraken ---
    p = subparsers.add_parser(
        "hold", help="Hold everyone (bare over a hold: show it, change nothing); --let ROOM... and --me let rooms speak on"
    )
    p.add_argument("--let", nargs="+", metavar="ROOM", help="Room tags (tts, notes) or session ids to let through")
    p.add_argument("--me", action="store_true", help="Let this session through")
    p.add_argument("--clear", action="store_true", help="Empty the let-through list first; with --let, only those rooms")
    p.set_defaults(func=cmd_hold)
    p = subparsers.add_parser("kraken", help="Release the kraken: everyone speaks again")
    p.add_argument("--drop", action="store_true", help="Drop what the hold kept first, so nothing held is replayed")
    p.set_defaults(func=cmd_kraken)

    # --- ledger ---
    p = subparsers.add_parser("ledger", help="What this session's hooks were asked to speak, in full, and what became of it")
    p.add_argument("--session", help="A session id (default: this session)")
    p.add_argument("--last", type=int, default=20, help="The newest N rows (0 = all)")
    p.add_argument("--sessions", action="store_true", help="List the sessions that have a ledger, with row counts")
    p.add_argument("--full", action="store_true", help="Print each row's whole text")
    p.add_argument("--json", action="store_true", help="JSON rows")
    p.set_defaults(func=cmd_ledger)

    # --- render ---
    p = subparsers.add_parser(
        "render",
        help="This room's words from a file as an audio clip (m4a), made by the daemon, never played; prints its path",
    )
    p.add_argument("--from-file", metavar="PATH", help="The text to speak, filtered as a reply")
    p.add_argument("--id", help="The clip's name: ~/.claude-tts/render/<room>/<id>.m4a (letters, digits, . _ -)")
    p.add_argument("--wait", type=float, default=RENDER_DEFAULT_WAIT_S, help="Seconds to wait for the clip")
    p.add_argument("--done", metavar="ID", help="Delete a used clip and its card")
    p.set_defaults(func=cmd_render)

    # --- summon ---
    p = subparsers.add_parser(
        "summon",
        help="Call the person: this room's words next, through their hold (never a call), louder; exit 0 once played",
    )
    p.add_argument("text", nargs="+", help="What to say, e.g. 'JMO I need your help!'")
    p.add_argument(
        "--volume", type=int, default=SUMMON_DEFAULT_VOLUME, help="Output volume floor while it plays, 1-100 (macOS)"
    )
    waiting = p.add_mutually_exclusive_group()
    waiting.add_argument(
        "--wait", type=float, default=SUMMON_DEFAULT_WAIT_S,
        help="Seconds to wait for the outcome; 0 queues and exits 1 (queued is not heard)",
    )
    waiting.add_argument(
        "--no-wait", action="store_true",
        help="Queue it and exit 0 at once; for a caller whose job ends at the queue (exit 1 refused or no daemon)",
    )
    p.add_argument(
        "--sound",
        choices=summonsound.SOUNDS,
        help="The sound before the words; default: config summon_sound on the playing machine, else chime",
    )
    p.set_defaults(func=cmd_summon)

    # --- verify ---
    p = subparsers.add_parser(
        "verify",
        help="Check installed voices against their pinned SHA-256 and look for distrusted CA roots (local, exit 1 if affected)",
    )
    p.add_argument("--all", action="store_true", help="Also print the checks that passed")
    p.add_argument("--json", action="store_true", help="Every check as JSON")
    p.set_defaults(func=cmd_verify)

    # --- install ---
    p = subparsers.add_parser("install", help="Install/upgrade Claude Code TTS")
    p.add_argument("--upgrade", action="store_true", help="Upgrade existing installation")
    p.add_argument("--uninstall", action="store_true", help="Remove installation")
    p.add_argument("--check", action="store_true", help="Check for updates")
    p.add_argument("--dry-run", action="store_true", help="Show what would be done")
    p.set_defaults(func=_stub)

    # --- handy ---
    p = subparsers.add_parser("handy", help="Handy voice analyzer")
    handy_sub = p.add_subparsers(dest="handy_command")
    handy_sub.add_parser("watch", help="Watch for new recordings").set_defaults(func=cmd_handy)
    hs = handy_sub.add_parser("analyze", help="Analyze recordings")
    hs.add_argument("path", nargs="?", help="Specific WAV file to analyze")
    hs.set_defaults(func=cmd_handy)
    hs = handy_sub.add_parser("recent", help="Show most recent tone analysis")
    hs.add_argument("--age", type=float, default=60.0, help="Max age in seconds (default: 60)")
    hs.set_defaults(func=cmd_handy)
    hs = handy_sub.add_parser("tone-context", help="Output voice tone for hook injection")
    hs.add_argument("--age", type=float, default=600.0,
                    help="Max age in seconds of a recording to match (default: 600)")
    hs.set_defaults(func=cmd_handy)
    handy_sub.add_parser("status", help="Show analyzer status").set_defaults(func=cmd_handy)
    p.set_defaults(func=cmd_handy)

    # --- release ---
    p = subparsers.add_parser(
        "release", help="Tag HEAD's version (signed), push, wait for GitHub to publish"
    )
    p.add_argument("--check", action="store_true", help="Preflight and gate only; print the plan")
    p.add_argument("--notes", help="Release notes (first line summary); default: HEAD commit")
    p.add_argument("--dry-run", action="store_true", help="Everything but tag and push")
    p.add_argument("--no-wait", action="store_true", help="Push and return without waiting")
    p.add_argument("--wait-ci", action="store_true", help="Wait for HEAD's ci run (with ci-wait) instead of refusing")
    p.set_defaults(func=cmd_release)

    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        sys.exit(0)

    if hasattr(args, "func"):
        args.func(args)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
