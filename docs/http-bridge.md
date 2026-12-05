# HTTP bridge: reading a web page aloud in the house voice

The daemon is fed by files. Hooks write JSON into `~/.claude-tts/queue/` and the daemon plays
them in order. A page in a browser cannot write files, so the daemon can open a small HTTP
surface on loopback that does the same thing a hook does, and reports back where each message
is in its life so the page can highlight the words as they are spoken.

It is off by default. It is a listening socket on your machine, even if only on `127.0.0.1`,
so it stays off until you turn it on, and every request needs a bearer token.

## Turn it on

```bash
claude-tts bridge enable            # writes "http": {"enabled": true, ...} to config.json
claude-tts bridge token             # prints the token; give it to your userscript
claude-tts daemon restart
claude-tts bridge status
```

Config block, with defaults:

```json
"http": {
  "enabled": false,
  "port": 7457,
  "bind": "127.0.0.1",
  "allowed_origins": []
}
```

The token lives in `~/.claude-tts/http-token`, mode 600, created on first enable.

## Who can call it

A page loaded from a normal website is subject to two gates before any request lands here:

- **Its own Content Security Policy.** The claude.ai artifact viewer blocks every `fetch`, XHR
  and WebSocket to any host outside the page's origin, loopback included. A script inline in an
  artifact cannot reach the bridge at all. A userscript (Violentmonkey, Tampermonkey) can, because
  `GM_xmlhttpRequest` runs in the extension and is not bound by the page's CSP.
- **CORS.** If a page does call directly, the bridge answers `OPTIONS` and echoes the `Origin`
  only when it is in `allowed_origins` (`claude-tts bridge allow-origin https://example.com`).
  Requests carrying an `Origin` not on the list get `403`. A userscript sends no `Origin`, so the
  list is empty by default.

Either way the token is required. Missing or wrong: `401`.

## Routes

All bodies and responses are JSON. Header on every request:
`Authorization: Bearer <token>`.

### `GET /health`

```json
{"ok": true, "version": "9.12.0"}
```

If the daemon is not running the port is closed and the connection is refused; there is no
separate "daemon down" answer because the bridge lives inside the daemon.

### `GET /voices`

```json
{"active": "claude-connery",
 "personas": {"claude-connery": {"description": "Northern English, warm and dry", "speed": 1.8}}}
```

### `POST /speak`

```json
{"text": "One block of prose. Usually a paragraph, a heading, or a list item.",
 "persona": "claude-connery",
 "source": "artifact",
 "label": "PR 1223 cascade",
 "want_marks": true,
 "lane": "background"}
```

- `text` is required. Longer than the persona's `max_chars`: `413`.
- `persona` is optional. Omitted with a `session`, it is that room's own, as a hook picks it:
  the session file's persona, else `project_personas[session]`, else the active persona; a
  room's choice that names no configured persona is passed over (9.79.0). Omitted without a
  `session`: the active persona. Named and unknown: `400`.
- `room_voice` is optional, `true` or `false` (anything else: `400`). `true` asks for the
  room's own persona and nothing else: the session file's persona, else
  `project_personas[session]`, never the active persona. A room with neither: `409`
  `{"error": "this room has no voice of its own", "session": ...}`, and nothing is queued. It
  needs a `session` and excludes `persona` (either missing or both sent: `400`). This is for
  a client whose rule is "the exact voice or none" (9.86.0).
- `source` is a short label for who is speaking. It becomes the speaker key
  (`session_id` "browser", `project` "<source>:<label>"), so the daemon's speaker-change chime
  fires when a room and the page interleave, exactly as it does between two rooms. Default
  `browser`.
- `session` and `name` are optional, for a client that speaks for a room (another agent's
  hooks, say). `session` is the room's id, `owner--house--room` in letters, digits, `_` and
  single dashes (anything else: `400`); the message takes that room's place, so the announcement
  comes from the config's `speaker_lines` rules for that id (docs/speaker-lines.md; with the
  `rooms` set, "<name> of House <house>, in room <room>") and `claude-tts hold --let <room>` lets
  it through. `name` is 64 characters at most. `source` still keys `/jobs`
  and `/stop`.
- `want_marks` asks for timing. Costs one synthesis per sentence instead of one per block.
- `speed` is optional: a number from 0.5 to 4.0 (anything else: `400`) that replaces the
  persona's speed for this block only, for a page with its own speed control. The persona's
  `speed_method` still decides how it is applied: `"playback"` synthesises at 1.0 and the player
  plays faster, `"length_scale"` (and sherpa) synthesise at that speed. Marks are in listening
  time at the speed used. Omitted: the persona's speed, as before (9.78.0).
- `lane` is optional. `"background"` lets every message without it go first: a page reading a
  long document block by block sets it on every block, so a session's one-liner arriving
  mid-read is spoken at the next block boundary instead of behind every queued block. Within a
  lane the order is arrival order. Ageing (`max_age_seconds`) and depth trimming still count
  by arrival, so a background block that waits behind a busy session can age out; keep only a
  few blocks queued and top up as they finish.
  `"now"` is for a block a person just clicked to hear: it plays before everything queued. A
  room speaking when it arrives is cut off at the play loop's next poll (every 50 ms), the
  way a pause cuts it (in sentence mode, the sentence playing is cut), and resumes where it
  stopped, rewound a little, once no now block is left; then the queue goes on in order. Now
  blocks never cut each other: a second click queues behind the first (send `/stop` for the
  page's source first to replace a read; it also cancels a read of that source a click cut
  off). A person's hold that began before the click does not hold it: the click plays through
  and the rooms stay held. A toggle during that read (the hotkey, or `POST /pause` with `{}` or
  `{"paused": true}`) stops the read and keeps the hold; the next toggle releases. A hold begun
  during the read holds it (it plays first on release), and a recording holds it as it holds
  everything. Added in 9.58.0 (9.59.1 held every click; 9.60.0 lets a click through, JMO D112);
  an older bridge answers `400` for it, so a page can
  send it and resend without `lane` on that `400`. Any other value: `400`.

Response `202`:

```json
{"id": "3f9c2b7e1a04d5c6", "state": "queued"}
```

### `GET /jobs/<id>`

```json
{"id": "3f9c2b7e1a04d5c6",
 "state": "playing",
 "source": "artifact", "project": "artifact:PR 1223 cascade", "persona": "claude-connery",
 "speed": 1.8,
 "duration_ms": 8420,
 "started_at": 1790099395.068,
 "offset_ms": 0,
 "marks": {
   "sentence_timing": "exact",
   "word_timing": "estimated",
   "sentences": [{"i": 0, "c": 0, "start_ms": 0, "end_ms": 1840, "text": "One block of prose."}],
   "words":     [{"s": 0, "c": 0, "start_ms": 0, "end_ms": 310, "text": "One"}]}}
```

States: `queued`, `synthesizing`, `playing`, `paused`, `done`, `cancelled`, `failed`.

- `marks` appears once synthesis has finished and stays for the life of the job. Times are
  milliseconds of listening time, playback speed already applied, relative to the start of the
  block.
- `c` on every sentence and word is its character offset in the text you submitted. If your page
  spoke a transformed copy (abbreviations expanded, "#339" read as "issue 339"), map back by
  offset, not by counting words.
- `started_at` (epoch seconds) and `offset_ms` are set every time playback starts or resumes.
  After a pause the daemon rewinds a little, so `offset_ms` is where in the block the audio
  restarted. Highlight the word whose span contains
  `offset_ms + (now - started_at) * 1000`, and re-read both fields whenever `state` changes.
- `position_ms` is present in `paused` and `cancelled`: how far the listener got.
- `failed` carries `error`.
- Finished jobs are readable for five minutes, then `404`.

### `GET /jobs?source=<name>`

```json
{"source": "page",
 "jobs": [{"id": "3f9c2b7e1a04d5c6", "state": "done", "source": "page", "project": "page:PR 1223 cascade",
           "persona": "claude-connery", "lane": "background", "created_at": 1790099390.12}]}
```

Every job the daemon still has on record for that source, oldest first, in the `/jobs/<id>`
shape plus `created_at`. A page that was reloaded finds what it queued, resumes polling the one
that is playing, or stops the lot. Same five-minute memory for finished jobs. `source` is
required: `400` without it.

Poll at a few hertz. There is no streaming endpoint on purpose: `GM_xmlhttpRequest` streams
poorly and polling on loopback is free.

### `POST /stop`

```json
{"source": "artifact"}
```

Response:

```json
{"flushed": 3, "stopped_current": true}
```

Deletes every queued message from that source. If the message playing right now is from that
source, the player is killed and the message is cleared with no replay. Messages from rooms are
untouched, queued or playing.

### `GET /pause` and `POST /pause`

The daemon has one hold for everything it plays: the flag behind the pause hotkey and
`claude-tts pause`. These routes read and set that same flag, so a pause button on a page holds
the rooms too, and a hotkey press shows up on the page. There is no per-source pause; a page that
wants only its own reading to stop uses `/stop`. A person's hold can let named rooms through
(`let`, below): everyone else queues behind the scenes until the hold is released.

`GET /pause`:

```json
{"paused": true, "paused_by": "mic", "held_since": "2026-10-02T15:04:05Z",
 "held_until": "2026-10-02T15:07:05Z", "speaking": false,
 "current": {"id": "3f9c2b7e1a04d5c6", "source": "page", "project": "page:PR 1223 cascade"},
 "output_device": {"name": "MacBook Pro Speakers", "transport": "builtin", "checked_at": "2026-10-02T15:07:01Z"}}
```

- `output_device` is the Mac's default sound output as the daemon last saw it (it asks
  `system_profiler` every 15 s, off the play loop, and records the answer in
  `~/.claude-tts/output-device.json`): the device name, its transport without the profiler's
  prefix (`builtin`, `bluetooth`, `usb`), and when it was checked, RFC 3339 UTC. A round the
  profiler answers nothing leaves the last device standing with its own stamp, so `checked_at`
  is the freshness. `null` on a daemon that is not on macOS. A page shows a person whether the
  headphones are the output without a shell. Added additively in 9.49.0.
- `held_for_s` is the hold's age in seconds (`null` when not paused). `unheard`, `hold_cost`,
  `reel_ready` and `reel_last_at` are what a person's hold has kept from them, from the TLDL
  reel's status (`src/claude_code_tts/reel.py`, `~/.claude-tts/reel/status.json`), and only
  while it is the same hold: `unheard` is the replies the hold kept that have not played;
  `hold_cost` is what it dropped, by name (`trimmed` by max_depth, `stale` after a newer prompt,
  `expired`, `dropped` by `kraken --drop`); `reel_ready` is `true` when a reel is due: 50
  unheard since the last reel (stale ones not counted), or two hours since the hold began or
  the last reel, and never within an hour of the last one, so `unheard` can be past 50 while
  `reel_ready` is `false`; `reel_last_at` is when the last reel was made, RFC 3339 UTC, else
  `null`. A reel is the session `tldl`: a hold whose `let_through` names `tldl` lets it play,
  any other hold keeps it; at Resume one reel tells what the hold dropped when that holds a play
  or is ten replies or more. Outside a person's hold these read `0`, `{}`, `false`, `null`.
  Added additively in 9.74.0.

- `paused_by` is `user` for a person (hotkey, CLI, or this route) and `mic` for the mic watcher;
  `null` when not paused.
- `paused_from` is who wrote a person's pause, in words: the command (`claude-tts pause`,
  `claude-tts hold --clear`, `bridge POST /pause`), for a CLI its pid and the processes above it
  (a hotkey app, a shell under an agent), the host, the session and the UTC time, for example
  `claude-tts pause, pid 4242 under bash < claude, on mac, at 19:52:07Z`. `null` for a mic hold,
  when not paused, or for a pause written by a claude-tts older than 9.83.0, which named nothing.
  A person's pause is never lifted by the end of a recording, so when one nobody remembers
  sticks, this is the field that says where it came from. Added additively in 9.83.0.
- `held_since` is when the hold began and `held_until` is when the daemon lets a mic hold go by
  itself (`held_since` plus `mic_pause_max_s`), both RFC 3339 in UTC. A person's hold has no
  bound, so `held_until` is `null` there; both are `null` when not paused. A page that must not
  resume over a recording greys its Resume button while `paused_by` is `mic`, and can show the
  bound. Added additively (`held_*` fields), nothing else in the reply changed.
- `let_through` is the list of rooms a person's hold lets play (room tags such as `tts` or
  `notes`, or full session ids); empty for a mic hold and when not paused. The key for a
  friend is the room tag: the part of the session id after the last `--`, minus a leading
  `claude-code-` (`alice--claude--claude-code-tts` is `tts`). `house-presence who` lists the
  rooms awake.
- `mic_held` is true while a recording runs under a person's hold: the rooms let through wait
  for it too, and speak again when Handy stops.
- `meeting` is the call that holds every voice, beside whatever `paused` says: `{"apps":
  ["us.zoom.xos"], "since": "2026-10-27T15:00:02Z"}`, the apps that have the microphone (bundle
  ids, else `name[pid]`) and when the call took it, RFC 3339 UTC; `null` when there is none.
  While it is set nothing plays, not even a room let through, except a now block clicked after
  the call began (`since`): that is the person choosing to be heard in the call. `POST /pause`
  does not end it; the daemon's meeting watch does, once the microphone has been free for
  `meeting_release_after_s` (10 s). macOS 14.2 or later; off by default, `"meeting_hold": true`
  in config.json turns it on, and `meeting_ignore` lists apps that do not count (Handy by
  default). With the hold off it is always `null`. Added additively in 9.82.0.
- `speaking` is true while a player process is running.
- `current` is the message on deck, playing or held; empty between messages.

`POST /pause` with `{"paused": true}` or `{"paused": false}` sets the hold; an empty body `{}`
toggles it. `{"let": ["tts", "jmo"]}` holds everyone and lets those rooms play; it replaces the
list, so send the whole list each time (up to 32 entries of `[A-Za-z0-9_.-]`). `{"paused": false}`
releases everyone, list included (the kraken); `let` with `paused: false` is `400`. Anything else
in `paused`: `400`. The response is the `GET` shape plus `changed`,
false when the hold already matched. A room let through is heard (9.98.0): each room in `let`
whose voice switch (`/voice`, below) is off is turned on, every room named and not only the new
ones. The reply's `voice_on` lists the rooms turned on, logged as `Bridge turned on the voice of
<rooms>: let through, it was muted`, and that counts as `changed`. A name with no session here
has no switch and is passed over. Leaving the list never mutes: a room not let through is held,
and its replies are kept for the reel. In the other direction, every mute takes the room off the
list. So under a person's hold a room on the list is never muted, and a page's let-through box
and `claude-tts mute` are one bit.

An old list must not turn a voice back on (9.98.1 and 9.98.2; codex-tts asked for it in its
reads of 9.98.0 and 9.98.1). Say a page read the list, then someone ran
`claude-tts mute --room jmo`, and then the page sent its whole list again. Without a check, the
page would turn jmo's voice back on.

- Every `GET /pause` and `POST /pause` reply carries `let_rev`, a 16-character revision. It
  covers the person's hold, the rooms on its list and every session's mute (each session's own
  flag, the global `muted`, which is the mute of every session with no flag of its own, and
  `default_muted`, all read from `~/.claude-tts/mutes.d/` since 9.100.0). Order does not count,
  and any mute of any room moves it.
- Only a `let` sent with the current `let_rev` can turn a voice on. When anything that
  `let_rev` covers has moved since the page read it, the `POST` is refused with `409`. The
  reply is the state as it is now, with `changed: false` and an `error`, and nothing is
  written. Read again, show the person, and let them choose.
- A `let` sent with no `let_rev` turns no voice on. A muted room it names is left off the list
  (held and muted), and the reply lists it in `left_muted`. The daemon logs `Bridge left
  <rooms> muted and off the list`. The rest of the list is written, so a page that has not
  changed can still hold and let unmuted rooms through.
- The compare and the write are one step. Every mute, and every let-through move that goes
  with one, is an operation of one authority (mutes.py, 9.100.0): `claude-tts mute`, `mute
  --room`, `mute --all`, `unmute`, `unmute --all`, `voice`, `hold --let|--me`, `/voice`, this
  route's `let`, the installer menu's mute toggle and a hook's one-time inherit. On the
  daemon's machine an operation runs in the caller's process under the flock on
  `~/.claude-tts/voice.lock`, the lock this route holds from its compare to its write. A writer
  that holds the lock past 5 s gives `503`, and nothing is written.
- A sandbox's mute is applied by the daemon. flock does not cross a sandbox's mount (on
  2026-12-05 a sandbox took, at once, the flock the Mac daemon was holding on `daemon.lock`), so
  a caller whose host id (hostname and boot) is not the one the daemon wrote at its start
  queues the operation in `~/.claude-tts/voice-ops/`. The daemon applies it under the same lock
  before it reads the speech queue, on every loop pass and at its start before anything plays,
  and the caller waits for the outcome. So no mute, from anywhere, lands between this route's
  compare and its write.
- A queued operation is planned whole before anything is written: every entry it writes,
  stamped with the plan's time, the let-through list before and after, and its outcome. The
  plan goes into the operation's file first. A daemon that dies before the outcome replays the
  saved plan at its next pass: an entry written since is skipped, the list moves only if nobody
  wrote it since (`let_through_at` in playback.json), and the outcome is the plan's. The menu's
  global toggle carries the state its caller read and asks for the opposite, so a replay or a
  retry never flips it back (9.100.1, codex-tts).
- A mute lives in `~/.claude-tts/mutes.d/`, which no other writer touches: before 9.100.0 a
  `claude-tts speed` or `pronounce` that read its file before a mute could write the unmuted copy
  back. The daemon also reads the mute when a reply is about to play, so a stale write to
  `playback.json` that puts a muted room back on the list does not make it speak.
- An unmute follows the mute as it is now, never a list: a room comes back on only through an
  unmute, `voice on`, `/voice`, or a `let` with the current `let_rev`. A list a page or a
  sandbox wrote earlier turns nothing on.
- Not covered: the other fields of `playback.json` (pause, kraken, a hold with no list) are
  still written from a sandbox with no exclusion, so a stale write there can move a hold or put
  a room back on the list. It cannot unmute anything.
- An older claude-tts (a sandbox's pinned wheel) writes only the old keys (`muted` in
  sessions.d and config.json). Its mute counts for a session with no entry in mutes.d yet;
  where an entry exists, `claude-tts status` prints a `Skew:` line naming the disagreement.
- `let_rev` that is not a string is `400`.

While a click plays through a person's hold, `{}` and
`{"paused": true}` stop that read instead and leave the hold: `changed` is false and
`stopped_read` names the read's job id (9.60.0). Only the flag is written: the play loop polls it every
50 ms and stops the player itself, rewinding a little so nothing is lost on resume, exactly as
it does for the hotkey. A resume clears a mic hold as well, since a person pressing resume
knows better than the watcher.

### `GET /queue?by=room`

How far behind each friend is. One row per room with speech waiting, oldest first; a page's own
messages are grouped under their `source`; control messages are not counted.

```json
{"by": "room", "paused": true, "total": 7,
 "rooms": [{"room": "notes", "queued": 4, "oldest_queued_at": "2026-10-03T01:02:03Z",
            "oldest_age_s": 611, "held": true},
           {"room": "tts", "queued": 3, "oldest_queued_at": "2026-10-03T01:09:40Z",
            "oldest_age_s": 154, "held": false}]}
```

- `room` is the same key `let` takes, so a picker needs no mapping table.
- `oldest_age_s` is wall-clock age, hold time included: the answer to "how far behind am I".
- `held` is the hold as it applies to that room right now (a mic hold holds every room; a
  person's hold holds every room not in `let_through`).
- `by` other than `room`: `400`. The queue is read from disk on each call; poll it at a human
  pace (once a second is plenty).

### `POST /queue/drop`

Drops everything queued, rooms and pages alike, and leaves the hold as it is: the Flush button
for a backlog nobody wants to hear. The body is ignored (send `{}` or none).

```json
{"dropped": 221, "taken": true}
```

- It writes the same drop-all control as `claude-tts kraken --drop`. The daemon takes it at the
  top of its next pass, held or not, drops exactly the messages it names (by id), writes one
  `dropped (kraken)` outcome per hook message to the voice ledger, and settles each page job as
  `cancelled`. Speech that arrives after the request is kept.
- `dropped` is how many queued messages the request named. The reply waits up to five seconds
  for the daemon; `taken` false means the control is in the queue and the daemon has not acted
  on it yet (it will, before anything older plays). A message playing when the request lands
  finishes first, so a long one can make `taken` false.
- A message the hold or a now block cut off halfway is dropped too (it is not counted in `dropped`); a message
  playing with no hold is not, `/stop` is for a page's own.
- To release and drop in one step, call this, then `POST /pause` with `{"paused": false}`.
- A bridge older than 9.56.0 answers `404`. Added additively.

### `GET /voice?room=<room>` and `POST /voice`

A room's one voice switch: the same switch `claude-tts voice on|off` and `claude-tts mute|unmute
--room` flip (src/claude_code_tts/roomvoice.py). A page shows what this returns and keeps no copy.

```json
POST /voice {"room": "notes", "on": true}
{"room": "notes", "on": true, "audible": false,
 "reasons": [{"reason": "recording", "detail": "a recording holds every voice until it ends"}],
 "sessions": [{"session": "-Users-alice-code-notes", "muted": false},
              {"session": "alice--claude--notes", "muted": false}]}
```

- The switch is the room's session mute in `sessions.d`, every session of the room (its
  owner--house--room id and its Claude folder id, named as `let` names them). `on` is true when
  none of them is muted.
- `"on": true` unmutes every session of the room and, under a person's hold, adds the room to
  `let_through`. `"on": false` mutes them and removes every `let_through` entry that names the
  room. Neither starts or ends a hold; `/pause` stays the hold's switch.
- `audible` is `on` with nothing else in the way. `reasons` names each thing in the way, a
  short key and the words for a person: `muted` (the switch is off), `meeting` (a call holds
  every voice), `recording` (a recording holds every voice), `held` (a person's hold that does
  not let this room through, which only happens when the room was unmuted some other way, such
  as `/tts-unmute` in the room itself), `daemon` (never from the bridge, which is the daemon).
- A muted session says who muted it and when (9.97.0): `muted_by`, the writer in words
  ("claude-tts mute, pid 42 under bash < claude, on mac, session alice--claude--notes, since
  11:40:09Z 12-01 (6h12m ago)"), and `muted_since`, the epoch seconds. The `muted` reason's
  `detail` carries the same words. A later mute over a muted session keeps the first writer, an
  unmute drops both, and a mute written before 9.97.0 has neither key. A mute from this route
  names itself `bridge POST /voice`.

```json
GET /voice?room=notes
{"room": "notes", "on": false, "audible": false,
 "reasons": [{"reason": "muted", "detail": "switched off (alice--claude--notes muted by claude-tts mute, pid 42 under bash < claude, on mac, session alice--claude--notes, since 11:40:09Z 12-01 (6h12m ago))"}],
 "sessions": [{"session": "-Users-alice-code-notes", "muted": false},
              {"session": "alice--claude--notes", "muted": true,
               "muted_by": "claude-tts mute, pid 42 under bash < claude, on mac, session alice--claude--notes, since 11:40:09Z 12-01 (6h12m ago)",
               "muted_since": 1796125209.0}]}
```

- A room with no session file here answers `404`; a missing or malformed `room`, or an `on`
  that is not a boolean, `400`; a daemon without the switch (older than 9.90.0) `501` or `404`.
- `GET /voice` is a polled read: an answered one is not logged. A change is logged as
  `Bridge turned room <room> on|off`.

## Mute does not apply here

`muted`, `default_muted` and a session's own mute are decided by the hook before it writes a
queue file: a muted session never queues. The bridge writes queue files directly for a page,
which is not a session and has no mute of its own, so a bridge message speaks even when every
session is muted. That is by design: the person asked the page to read, and the way to stop it
is the page's own control (`/stop`) or the hold (`/pause`). A page that wants to honour a
house-wide silence can read `muted` from the config file itself; the bridge does not expose it.

## How timing is measured

With `want_marks`, the daemon splits the block into sentences on terminal punctuation, runs the
persona's engine once per sentence, measures each WAV, concatenates them, and divides by the
playback speed. Sentence boundaries are therefore exact for any engine. Words inside a sentence
are placed by character count, which is why `word_timing` says `estimated`. If any sentence fails
to synthesize the daemon falls back to one-piece synthesis and reports `sentence_timing:
"estimated"` with a single span.

Known cost: Piper loads its model per process, so a six-sentence paragraph pays six short loads
before the first word. Batching sentences through one Piper process is the planned follow-up if
that gap is audible. Real word boundaries from an engine that reports token timing (Kokoro) is
the follow-up after that.

## Threat model, plainly

Before this the daemon's inputs were files on your disk. With the bridge enabled, anything on
your machine that can reach loopback and read `~/.claude-tts/http-token` can make it speak.
That is the same set of things that could already write into `~/.claude-tts/queue/`, and the
bridge cannot change config, personas, or anything but the queue and its pause flag. Keep it disabled if you do not
use it.
