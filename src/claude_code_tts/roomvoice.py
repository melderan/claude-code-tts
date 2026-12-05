"""One room's voice: on or off, one truth, two ways in.

JMO, 2026-11-10: "There shouldn't be two mechanisms. Just one toggle with two interfaces to
reach please." He had muted a room with `claude-tts mute`; later he turned it on in hear,
which only added it to his hold's let-through list, and the room stayed silent while both
said it was on.

The truth is the room's session mute in sessions.d, the flag `claude-tts mute` has always
written. On also puts the room through a person's hold that is live, so on means heard; off
also takes it off that hold's let-through list, so the list never names a silent room.
Nothing here starts or ends a hold: a hold over everyone stays the person's own switch
(`claude-tts hold`, `claude-tts kraken`). The CLI (`claude-tts voice`, `mute --room`,
`unmute --room`) and the bridge (`GET /voice`, `POST /voice`) both come here; neither keeps a
copy. room_voice names every other reason an "on" room is not heard right now.
"""

from __future__ import annotations

from claude_code_tts import config as config_mod
from claude_code_tts import mutes
from claude_code_tts.state import (
    describe_mute_source,
    heartbeat_fresh,
    in_meeting,
    lets_through,
    read_playback_state,
    room_tag,
    write_playback_state,
)


def room_of(session_id: str) -> str:
    """The room name a session id is reached by: its tag (tts), or a folder id whole."""
    return session_id if session_id.startswith("-") else room_tag(session_id)


def room_sessions(room: str) -> list[str]:
    """The session ids in sessions.d that belong to a room, matched as `hold --let` matches.

    A full id, a room tag (tts) or the id's last segment; a Claude Code folder id
    (-Users-...-claude-code-tts) belongs to the room its path ends in, since one room's
    checkout is spoken under both its folder id and its owner--house--room id.
    """
    sessions_dir = config_mod.TTS_SESSIONS_DIR
    if not sessions_dir.is_dir():
        return []
    found = []
    for sf in sorted(sessions_dir.glob("*.json")):
        sid = sf.stem
        if lets_through(sid, [room]) and not sid.startswith("-"):
            found.append(sid)
        elif sid.startswith("-") and (sid == room or sid.endswith(f"-{room}")):
            found.append(sid)
    return found


def _muted(session_id: str, raw: dict) -> bool:
    """A listed session's mute as load_config resolves it: its own flag, else the global mute.

    default_muted applies only to a session with no file, and every listed session has one.
    The flag is read from mutes.d (mutes.py, 9.100.0), where no other writer reaches it.
    """
    return mutes.resolve(session_id, raw, has_file=True)


class NotApplied(RuntimeError):
    """A voice switch the authority did not apply (mutes.run's outcome says why)."""

    def __init__(self, outcome: dict):
        super().__init__(str(outcome.get("reason") or "not applied"))
        self.outcome = outcome


def _run(op: dict) -> dict:
    out = mutes.run(op)
    if not out.get("ok"):
        raise NotApplied(out)
    return out.get("result") or {}


def room_voice(room: str, *, daemon_up: bool | None = None) -> dict | None:
    """The room's switch and whether it is heard right now; None when no session is the room's.

    `on` is the switch. `audible` is on with nothing else in the way; `reasons` names each
    thing in the way, a short key and the words for a person: muted (the switch is off),
    meeting (a call holds every voice), recording (the person is dictating), held (a person's
    hold that does not let this room through), daemon (no daemon is speaking). daemon_up None
    reads the heartbeat; the bridge, which lives in the daemon, passes True.
    """
    sessions = room_sessions(room)
    if not sessions:
        return None
    raw = config_mod.load_raw_config()
    muted = [s for s in sessions if _muted(s, raw)]
    # Who muted each session and when (9.97.0), so a forgotten mute is found by its writer.
    origin = {s: mutes.session_origin(s) for s in muted}
    by = {s: describe_mute_source(origin[s]) for s in muted}
    state = read_playback_state()
    reasons: list[dict] = []
    if muted:
        each = [f"{s} muted" + (f" by {by[s]}" if by[s] else "") for s in muted]
        reasons.append({"reason": "muted", "detail": f"switched off ({'; '.join(each)})"})
    if in_meeting(state):
        apps = ", ".join(str(a) for a in state["meeting"].get("apps") or [])
        reasons.append({"reason": "meeting", "detail": f"a call holds every voice ({apps})"})
    elif state.get("paused"):
        if state.get("paused_by") != "user" or state.get("mic_held"):
            reasons.append({"reason": "recording", "detail": "a recording holds every voice until it ends"})
        if state.get("paused_by") == "user" and not any(lets_through(s, state.get("let_through")) for s in sessions):
            reasons.append({"reason": "held", "detail": "a person's hold does not let this room through"})
    if daemon_up is None:
        daemon_up = heartbeat_fresh()
    if not daemon_up:
        reasons.append({"reason": "daemon", "detail": "no daemon is speaking (heartbeat missing or old)"})
    return {
        "room": room,
        "on": not muted,
        "audible": not reasons,
        "reasons": reasons,
        "sessions": [_session_view(s, s in muted, origin.get(s), by.get(s, "")) for s in sessions],
    }


def _session_view(session_id: str, muted: bool, origin: object, by: str) -> dict:
    """One session of the room: muted, and for a mute that says who set it, muted_by and muted_since."""
    view: dict = {"session": session_id, "muted": muted}
    if muted and by:
        at = origin.get("at") if isinstance(origin, dict) else None
        view["muted_by"] = by
        view["muted_since"] = at if isinstance(at, (int, float)) and not isinstance(at, bool) else None
    return view


def set_room_voice(
    room: str, on: bool, *, daemon_up: bool | None = None, source: dict | None = None
) -> dict | None:
    """Turn the room on or off; the room's voice afterwards, or None when no session is the room's.

    On: every session of the room unmuted, and under a person's hold the room let through.
    Off: every session muted, and every entry of the hold's list that lets the room through
    removed. A hold is never started or ended here. source (state.pause_source()) is who turned
    the room off, kept with each session's mute as muted_from. Applied by the mute authority
    (mutes.run); NotApplied when it was not.
    """
    if not room_sessions(room):
        return None
    _run({"op": "room", "room": room, "on": on, "source": source})
    return room_voice(room, daemon_up=daemon_up)


def set_room_voice_here(room: str, on: bool, source: dict | None = None) -> bool:
    """set_room_voice's writes, for the authority under the voice lock; False when no session is the room's."""
    sessions = room_sessions(room)
    if not sessions:
        return False
    with config_mod.voice_lock():  # the mutes and the list move together (bridge let_rev, 9.98.1)
        for sid in sessions:
            mutes.write_session(sid, not on, source)
        state = read_playback_state()
        if state.get("paused") and state.get("paused_by") == "user":
            listed = [str(r) for r in state.get("let_through") or []]
            if on and not any(lets_through(s, listed) for s in sessions):
                write_playback_state(let_through=listed + [room])
            elif not on:
                take_off_the_list_here(sessions)
    return True


# One bit (JMO, 2026-12-02: "I was hoping that the toggle box in HEAR is just a graphical toggle
# for the same thing you are doing"). hear's box writes the hold's let-through list (POST /pause
# let); `claude-tts mute` writes the session mute. On 12-02 the box let a room through while a
# session mute kept it silent. The rule both ways keep: under a person's hold, a room on the
# let-through list is never muted. Letting a room through turns its voice on, and a mute takes
# the room off the list. A room off the list and unmuted is held, as before: its replies are
# kept for the reel, not dropped.


def voice_on_for(rooms: list[str], *, daemon_up: bool | None = None) -> list[str]:
    """Turn on the voice of each room let through whose voice is off; the rooms turned on.

    For the writers of the let-through list (the bridge's POST /pause let, `claude-tts hold
    --let|--me`), so a room let through is heard. A name with no session here (the reel's
    `tldl` before it first speaks, a browser label) has no switch and is passed over. Applied
    by the mute authority; NotApplied when it was not.
    """
    return list(_run({"op": "let", "rooms": list(rooms)}).get("turned_on") or [])


def voice_on_for_here(rooms: list[str]) -> list[str]:
    """voice_on_for's writes, for the authority under the voice lock."""
    turned = []
    for room in dict.fromkeys(rooms):
        sessions = room_sessions(room)
        raw = config_mod.load_raw_config()
        if sessions and any(_muted(s, raw) for s in sessions):
            set_room_voice_here(room, True)
            turned.append(room)
    return turned


def take_off_the_list(session_ids: list[str]) -> list[str]:
    """Under a person's hold, remove every let-through entry that lets one of these sessions through.

    For every mute: a muted room on the list is the 12-02 case, a box that says heard over a
    silent room. Returns the entries removed; no hold, or nothing on the list for them, is [].
    Applied by the mute authority; NotApplied when it was not.
    """
    return list(_run({"op": "off_list", "sessions": list(session_ids)}).get("off_list") or [])


def take_off_the_list_here(session_ids: list[str]) -> list[str]:
    """take_off_the_list's writes, for the authority under the voice lock."""
    with config_mod.voice_lock():
        state = read_playback_state()
        if not (state.get("paused") and state.get("paused_by") == "user"):
            return []
        listed = [str(r) for r in state.get("let_through") or []]
        gone = [e for e in listed if any(lets_through(s, [e]) for s in session_ids)]
        if gone:
            write_playback_state(let_through=[e for e in listed if e not in gone])
        return gone


def describe(view: dict) -> str:
    """One line for a person: "Room tts: on, heard" or "Room tts: on, not heard: <why>; <why>"."""
    head = f"Room {view['room']}: {'on' if view['on'] else 'off'}"
    # An off room says who switched it off and since when, where the mute recorded it (9.97.0).
    by = [f"{s['session']} by {s['muted_by']}" for s in view["sessions"] if s.get("muted_by")]
    if by:
        head += f" (muted: {'; '.join(by)})"
    others = [r["detail"] for r in view["reasons"] if r["reason"] != "muted"]
    if view["audible"]:
        return f"{head}, heard"
    if not others:
        return head
    return f"{head}, not heard: {'; '.join(others)}"
