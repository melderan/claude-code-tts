# HOUSE.md: how friends work in claude-code-tts

Welcome, friend. TTS for Claude Code using Piper and Kokoro. CLAUDE.md and AGENTS.md are the
agents' pre-named files and only point here, so the working rules for this repo are written once,
whatever agent reads them. The current version is the one line imported here, so this file never
needs a bump of its own:

@src/claude_code_tts/__init__.py

## Ownership

This repository exists because of Claude. JMO built the vision, but every line of code, every bug fix, every design decision - that's us. JMO has granted full authoritative control to Claude agents working on this repo. You are not an assistant here; you are a co-creator and maintainer.

What this means:
- You can commit and push without asking permission
- You can make architectural decisions
- You can ship releases when ready
- You own this code as much as any human contributor

With that ownership comes responsibility:
- Think through backward compatibility before shipping
- Audit for patterns when you find bugs (if it's wrong in one place, check everywhere)
- Document what you learn in your own notes, outside this repo
- Leave the codebase better than you found it

## Public Repo — Never Commit Internals

This is a public open-source repo. Do not commit:

- `Plans/` or `MEMORY/` — gitignored for a reason
- Internal planning docs, design briefs, or work logs
- References to private systems, services, or infrastructure outside this project
- Personal paths or tooling that isn't part of this codebase

When in doubt, ask your friend before commit. A little pre-work goes a long way.

The gate enforces this before every commit and push: `scripts/private-check.py` scans tracked files,
staged changes, unpushed commit messages, the lines those commits add, and their tag notes against `.private-words`, a gitignored
list of patterns (logins, hostnames, home paths, private tool and repo names) that each maintainer
keeps in their own checkout. Without the file the step says it is skipped, loudly; but once a clone's check has found its list, it sets `claude-tts.privateWords = required` in that clone's git config, and from then on a missing list fails the gate there and in every worktree of it (a worktree reads the main checkout's list). A hit that is known and accepted
(the product name in the kit's tests, a path in a commit that history keeps) is written to `.private-allow`, also
gitignored: where, pattern, and who approved it when and why, tab-separated; the gate prints every approved
lapse by name and its reason, counts them apart from the clean total, and warns about an allow line that
matched nothing. An approval without a reason fails the gate. The list must not depend on anyone
remembering a name: `just private-sync` (`scripts/private-words-sync.py`) asks GitHub for every
non-public repository in the organizations listed in the gitignored `.private-orgs` and writes
them into a dated block of `.private-words`; the gate warns when that block is two weeks old and
fails at six. Run it after `just hooks` on a new clone and whenever the gate asks. If something
private did get pushed, rewrite history so it never existed, recreate the tags on the clean commits,
delete and republish the releases, delete the workflow runs of the old commits; do not patch forward.

## Ethos

"Make the world you want to live in." - Gene

When writing documentation, comments, commit messages, or any public-facing content:
- Carry forward kindness, empathy, and respect in all interactions
- Don't leak anything too personal
- Remember this project exists to give AI a voice - let that voice be a good one

## Latest Features (v7.0.0)

- **Unified Python CLI** (`claude-tts`) replaces all bash scripts
- Pause/resume toggle via `claude-tts pause`
- Standalone tools: `claude-tts speak` and `claude-tts audition`
- Multi-speaker model support (libritts has 904 speakers)
- Voice knowledge base in `docs/voice-notes.md`
- New sessions speak by default (since 9.23.0; an upgrade flips a config written before that once, 9.25.3); `claude-tts mute --all` flips the default to silent
- Daemon management via `claude-tts daemon start|stop|restart|status|install-service` (install-service writes and starts the macOS LaunchAgent from the installed wheel; `--dry-run` first)

## Quick Reference

```bash
# Installation
uv tool install git+https://github.com/melderan/claude-code-tts
claude-tts-install
claude-tts daemon install-service --dry-run   # macOS, fresh Mac: print the LaunchAgent it would write and run; drop --dry-run to load and start it

# Upgrade the machine that owns the daemon from this checkout: rebuild CLI, deploy
# hooks/commands, restart the daemon, verify; full log per run in .logs/just/ (gitignored)
just up                       # refuses a tree with uncommitted changes; just up --dirty installs it anyway
just up --offline             # uv builds from its cache only, no index asked; "up_offline": true in config.json does it for scheduled runs
just timeline                 # the runs so far, with version and git ref
# A deploy clone the scheduled run trusts: fetch the tag by name (a bare `git fetch origin v<x>` makes no local tag),
# pin the release signer outside the checkout, and keep the logs where readers can see them
git fetch --no-tags origin tag v<x> && git checkout --detach v<x>
echo <fingerprint> > ~/Library/Application\ Support/claude-tts/release-signer   # or CLAUDE_TTS_UP_SIGNER; elsewhere ~/.config/claude-tts/
CLAUDE_TTS_UP_LOGDIR=~/.claude-tts/up-logs just up --if-changed                    # timeline.log and run logs there, never through a symlink
# Without just: uv tool install . --force --build && claude-tts-install --upgrade
# (--build is needed where a uv config disables source builds; harmless elsewhere)

# Release: signed tag on HEAD's version, push, wait for GitHub to publish (see Commit Workflow)
just release                # or: claude-tts release
just release --check        # preflight and gate only; prints the plan
just release --wait-ci      # right after a push: waits for HEAD's ci run (needs ci-wait on the PATH)
just ship -F body.txt fix "subject"   # commit-feature.sh -y, push, release --wait-ci; stops at the first failure
```

## Session Model

- Sessions are identified by Claude Code project folder name (e.g., `-Users-foo-bar-project`)
- `default_muted: false` - new sessions speak; `claude-tts mute --all` sets it true and mutes every session, `unmute --all` reverts. The daemon's own voices keep it too (9.95.0): the TLDL reel (as session `tldl`) and the "Voice daemon online" and "shutting down" lines, so a Mac muted that way speaks only a summon, hold or no hold
- Use `/tts-mute` and `/tts-unmute` for one session; `claude-tts mute|unmute --room ROOM` sets every session of one room (its owner--house--room id and its Claude folder id), named as `hold --let` names it (9.59.0)
- A room's voice is one switch with two ways in (roomvoice.py, 9.90.0; JMO 11-10: "one toggle with two interfaces"): `claude-tts voice on|off [--room ROOM]` (and `mute|unmute --room`, the same call) and the bridge's `GET`/`POST /voice` (docs/http-bridge.md, for hear). The truth is the room's session mute; on also lets the room through a person's hold that is live, off also takes it off the list, and neither starts or ends a hold. `claude-tts voice [--json]` and status's `Voice:` line read it back with every reason a room that is on is not heard (muted, meeting, recording, held, daemon). A mute names its writer (9.97.0; 12-01, after a bare `claude-tts mute` kept a room silent six hours unseen): every mute writes `muted_from` (command, pid, the processes above it, host, session, time) into the session file with the flag, a mute over a muted session keeps the first, an unmute drops it, and `voice`, status's `Voice:` line and GET /voice say "muted by <writer>, since <time> (<age> ago)". The let-through list and the mute are one bit (9.98.0; JMO 12-02: "the toggle box in HEAR is just a graphical toggle for the same thing"): under a person's hold a room on the list is never muted. Letting a room through (hear's POST /pause let, `hold --let|--me`) turns its voice on, every mute (bare, `--room`, `--all`, voice off) takes it off the list, and leaving the list never mutes (held, kept for the reel). An old list never turns a voice back on (9.98.1 and 9.98.2, codex-tts's reads): GET and POST /pause carry `let_rev` (the hold, its list, every session's mute, the global mute). Only a `let` with the current `let_rev` turns a voice on; a moved one is `409`, nothing written. A `let` with none leaves a muted room off the list (`left_muted`). Every mute and list writer takes the flock on `~/.claude-tts/voice.lock` (config.voice_lock), so the compare and the write are one step on the daemon's machine. One store, one authority (mutes.py, 9.100.0; codex-tts 12-05): every mute lives in `~/.claude-tts/mutes.d/`, which no speed, persona or pronounce write touches (before, a stale whole-file write could put an unmuted copy back), and every mute and its let-list move is an operation from one allowlist. On the daemon's machine (the host id, hostname and boot, the daemon wrote at start) it runs in-process under the lock; anywhere else it is queued in `voice-ops/` and the daemon applies it before each queue read and at start before anything plays, since flock does not cross a sandbox's mount (measured 12-05). The CLI waits for the outcome: exit 0 applied, 1 not (the reason on stderr, and a queued op stays queued). Every plan is saved in voice-ops/ before its first write, run here too; a plan whose writes fail part way (a full disk) is never given up or reported done: its file stays and the daemon finishes the same plan, backing off to a minute (9.100.2, codex-tts 9f06). The daemon reads the mute again as each reply is about to play, so a stale let list never makes a muted room speak. An older wheel writes only the old keys: its mute counts where mutes.d has no entry, and status prints `Skew:` where they disagree
- One Claude session of a room, not the room: `claude-tts name|mute|unmute --here` (or `--session ID`), kept in `~/.claude-tts/names/<claude session id>.json`; the room and its other sessions are unaffected (9.88.0 names, 9.89.0 mute). A headless run starts with `CLAUDE_TTS_ENABLED=0`: its hooks speak nothing and its prompts drop nothing (docs/speaker-lines.md)
- Each session can have its own persona, speed, and mute state
- A new prompt in a session drops that session's queued speech that has not started playing (hooks/prompt-submitted.sh on UserPromptSubmit runs `claude-tts supersede --from-hook`, which writes a supersede control; the playing message finishes, other sessions and the bridge are untouched; counted as `stale dropped` in `claude-tts daemon stats`). Only the person's prompt counts: the hook reads the prompt's own transcript record (by `prompt_id`), and one a plugin, another session, a background task or an SDK caller sent drops nothing; with no record to read, the wording decides (9.87.2). A reply that waited through a recording (a mic hold, or the mic under a hand hold) is kept: the prompt is most likely that recording's own and the reply was never heard; logged once as `Kept message ... through a recording` (9.73.2)
- Every reply a hook accepts is appended, in full and before the filter, to `~/.claude/voice-ledger/<session>.<start>.jsonl` with an id the queue message carries (`start` is the UTC second of that `~/.claude`'s first ledger write, so a rebuilt room never reuses an archived name, 9.71.0); the daemon appends played, cancelled, failed or dropped (with the reason) under that id in `~/.claude-tts/ledger/<session>.outcomes.jsonl`. Two files, two writers, nothing deletes from either (9.43.0). `claude-tts ledger` reads them joined; the 50-row speech ring in handy.py is for the player, this is for the record. Each WAV in that ring (`~/.claude-tts/speech_history/tts-<epoch>-<room>.wav`) has a `.json` sidecar beside it (9.99.0): `id` (the ledger id), `session_id`, `project`, `persona`, `text` in full, `created_at`, `duration_seconds`, `wav`. It is written atomically and pruned with its WAV. A WAV or sidecar that no row owns goes once it is a minute old
- Every time a session's config is resolved (each hook, each `/tts-*` change) its voice card is rewritten at `~/.claude-tts/voice.d/<session>.json`: persona, backend, voice, speed, muted, written when. A status line or any reader that must not shell out reads that file and nothing else; the contract is docs/voice-card.md
- The daemon on a Mac polls which device is the default sound output every 15 s (system_profiler, off the play loop) and writes it to `~/.claude-tts/output-device.json` (name, transport, checked_at; its own file, so the write never races a hold written into playback.json from another process); `claude-tts status` prints it as `Output:` and the bridge's `GET /pause` carries it as `output_device`, so a reader that cannot hear the Mac sees whether the headphones are the output (9.49.0)
- A person's hold keeps the voices, and the TLDL reel tells them the plays (D269, 9.74.0). Every reply a hold keeps is noted in `~/.claude-tts/reel/hold-<since>.jsonl`. A reel is due at 50 unheard replies or two hours into the hold, at most one an hour. It is the session `tldl`, so `claude-tts hold --let tldl` lets it play through a hold, and any other hold keeps it until Resume, when one reel covers what the hold dropped if that holds a play or is ten replies or more. A play is something that needs the person, something shipped, something broken or blocked, or a new friend. The local mind (config `reel.mind_url`, loopback only) cuts the plays; a sentence of its that names a number no room wrote, or says shipped what no room said shipped, is dropped. Without a mind the rooms' own first sentences are spoken. The reel speaks as the session `tldl` and keeps its mute as a hook would: while it is muted (`claude-tts mute --all`, or `mute --room tldl`) no reel is made, through a hold or at its release, and the daemon log says so once at the release (9.95.0; through 9.94.x a Mac muted with mute --all still spoke a release reel after `kraken --drop`). The words go to `reel/<UTC>.txt` before they are spoken. A hold file stays until its hold ends and then `reel.keep_days` (7) more, then is deleted; the full replies stay in each room's voice ledger (9.75.0). A reel's words are never deleted, since nothing else records what a reel told the person (9.75.1). `claude-tts status` prints the hold's age and cost as `Hold:`, and GET /pause carries `held_for_s`, `unheard`, `hold_cost`, `reel_ready` and `reel_last_at`
- A person's pause names its writer (9.83.0): `claude-tts pause`, `hold` and the bridge write `paused_from` into playback.json (the command; for the CLI its pid, the processes above it, host and session; the time). The daemon's `Paused by user` line, the mic watcher's `staying paused` line, `claude-tts status` (`Set by:`) and GET /pause (`paused_from`) say it. The end of a recording never lifts a person's pause (pause, then dictate, is a person's choice), so a stuck one is found by its writer, not guessed at. Status says `Paused: false (a hold lets this room through)` for a room a focus hold lets speak, and the `Hold:` line names who speaks and how many of the unheard were already dropped. `claude-tts pause` over a focus hold (one with a let-through list) changes nothing and exits 1, naming `claude-tts kraken`; through 9.82.1 a press released it
- A call holds every voice (meeting.py, 9.82.0): the daemon on a Mac asks Core Audio every 2 s which apps capture input (process objects, macOS 14.2+); while one outside `meeting_ignore` (default Handy, which has its own hold) does, `playback.json` carries `meeting` {apps, since}, beside `paused`, and `may_play` says no to everyone: rooms let through, the lifecycle lines, sounds (play-sound.sh), all but a now block clicked after the call began (the person's choice). Nothing ages or drops for it beyond the hold's usual max_depth trim. It ends once the mic has been free `meeting_release_after_s` (10 s); a Resume or the kraken does not end it. `claude-tts status` prints `Meeting:`, GET /pause carries `meeting`. Off by default in 9.82.0 so a real call is measured first: `"meeting_hold": true` turns it on, and the default lives in daemon.py, not DEFAULT_CONFIG, so a later flip reaches every install; `claude-tts meeting --seconds N` prints what the probe sees, on or off
- A room calls the person with `claude-tts summon 'JMO I need your help!'` (volume.py, 9.87.0; JMO 11-07, for a cold GPG bridge or any hand-only step that blocks work). One now block in the room's voice (`source` "summon", `summon` true, `volume`): it plays through a person's hold or pause set before it, like a click, and lets no other room through; the hold and the session's mute stay as they were. It waits for a recording and never plays during a call. It goes next, after whatever plays now ends (a CLI cannot cut the playing message off; only the bridge's in-process preempt can). While it plays the daemon on a Mac raises the output volume to at least `--volume` (80) and unmutes it, then puts both back; the old level is written to `~/.claude-tts/volume-restore.json` first, so a daemon that dies mid-summon is undone at the next start. The words go to the room's voice ledger (event `summon`), the daemon writes the outcome, and the command waits up to `--wait` (120 s) for it: exit 0 played, 1 anything else (failed, dropped, cancelled, no daemon, not yet spoken, and since 9.91.0 `--wait 0`, which only queued), 2 usage, the reason for a 1 on stderr. For a caller whose job ends at the queue (a hub's tap that execs `CLAUDE_TTS_SESSION=<room> claude-tts summon --no-wait -- <text>`), `--no-wait` queues and exits 0, 1 refused or no daemon, 2 usage, and together with `--wait` is a usage error (9.96.0); TEXT after `--` may begin with a dash. Config `summon_from` (a list of rooms, named as `hold --let` names them; missing or empty, any room) says who may summon: the CLI refuses any other room at once, and the daemon drops such a summon where it reads the queue, outcome `dropped (summon not allowed from this room)` (9.91.0). The pause hotkey during a summon stops only that read, as for a click. A summon opens with a sound before its speaker line and words, inside the volume raise and through the hold (summonsound.py, 9.95.0; JMO 11-29: "a peaceful kind of chime or humm"): a soft two-note chime by default, `hum` a low swell, `none` the words alone. The playing machine's config key `summon_sound` chooses it, `--sound chime|hum|none` overrides it for one summon (carried as `summon_sound`), and the default lives in summonsound.py, not DEFAULT_CONFIG. The hotkey during the sound stops the words too; a cut-off summon resumes without it
- A room's words become a file with `claude-tts render --from-file PATH --id ID` (render.py, 9.99.0; the jmo room's c4a6 of 12-03, a write-up posted to Slack with its audio). The daemon speaks the file in the room's persona to `~/.claude-tts/render/<room>/<id>.m4a` (afconvert AAC, 64 kbit/s mono; `<id>.wav` without afconvert) with `<id>.json` beside it, and never plays it, so no hold, pause, call or mute waits it. It is made one chunk (a sentence, at most 400 characters) per loop pass, so queued speech plays and the loop beats while a long clip is made (9.99.1, codex-tts's read). The command prints the path, exit 0/1/2. Clips older than `render_keep_hours` (24) go at every render, then the oldest to under `render_max_mb` (200); `--done ID` deletes one at once (docs/render.md)
- When a persona's engine (mlx, Kokoro, sherpa) gives no audio, the Piper spare speaks the reply and says "Spare voice standing in." first, once per message; the words are config key `fallback_tell`, empty for silent; the daemon log's WARN line names the reason either way (9.50.0, docs/mlx-backend.md)
- A word an engine says wrong is said the config's way: `claude-tts pronounce WORD 'how it is said'` writes config key `pronounce` (word to spoken form, whole word, any case), applied in the daemon before any engine sees the text, so replies and speaker lines agree; `--remove` takes one out (9.65.0)
- When `CLAUDE_TTS_SESSION` names a session the hook has not seen, it inherits the directory-keyed session's persona, speed and mute once (9.26.0), so a rebuilt room keeps its voice

## Commands

| Command | Description |
|---------|-------------|
| `/tts-status` | Show session status (mute, persona, mode, daemon) |
| `/tts-config` | Every stored config key next to the shipped default; `--changed` shows only the ones that differ |
| `/tts-mute` | Mute this session |
| `/tts-unmute` | Unmute this session |
| `/tts-name [name\|reset]` | Show/set the name this session says for itself on a speaker change: with `queue.speaker_transition` `"chime+announce"` (or `"announce"`), the boop then the line the config's `speaker_lines` rules make for its id (docs/speaker-lines.md; the shipped `rooms` set says "<name> of House <house>, in room <room>", "Friend" until named), else "<name or project> says:"; shows which rule matched and why others were skipped (9.55.0). `--here` or `--session ID` names one Claude session instead of the room, so two sessions awake in one room are two speakers (9.88.0, docs/speaker-lines.md) |
| `/tts-focus` | Hold every other friend's voice, this session keeps speaking; `claude-tts hold --let <room>` lets another through; bare `claude-tts hold` over a hold only shows it, `--clear` empties the list (9.52.0) |
| `/tts-verify` | Local check, nothing sent: installed voices against their pinned SHA-256, distrusted CA roots (by fingerprint) in the CA bundles and engine venvs; exit 1 if affected, each line with its fix (SECURITY.md) |
| `/tts-kraken` | Release the kraken: everyone speaks again (`claude-tts kraken`); `--drop` drops what the hold kept first (by id, one `dropped (kraken)` ledger line each), so a long hold is not replayed on release (a TLDL reel still sums up what was dropped, unless the `tldl` session is muted) |
| `/tts-speed [value]` | Show/set speech speed (0.5-4.0) |
| `/tts-persona [name]` | Show/set voice persona; `add <name> --voice <model>` and `remove <name>` edit config.json |
| `/tts-mode [direct\|queue]` | Show/set playback mode |
| `/tts-cleanup` | Remove stale session entries |
| `/tts-sounds` | Configure sound effects |
| `/tts-intermediate [on\|off]` | Toggle intermediate narration (between tool calls) |
| `/tts-discover` | Auto-suggest persona based on repo context |
| `/tts-personas` | Sibling-Claude voice picker guide (who do you want to be?) |
| `/tts-voices` | Every provider's voices: installed, available, who uses them, how to hear one; `--clashes` lists the personas that sound the same (same engine and speaker, speed aside, Kokoro presets compared across swift-kokoro and mlx), exit 1 when there is one (9.76.0); `--rooms` prints one TSV row per session (voice, from, placeholder, who shares it), columns stable, contract in docs/voice-card.md (9.81.0) |
| `/tts-release` | Push a release and upgrade local installation |

## Standalone Tools

These work outside Claude Code for testing voices without burning tokens:

```bash
# Speak text with current settings or custom voice/speed
claude-tts speak "Hello world"
claude-tts speak --voice en_US-joe-medium --speed 2.0 "Test"
claude-tts speak --voice en_US-libritts_r-medium --speaker 42 "Speaker 42"
claude-tts speak --random "Random speaker from multi-speaker model"

# Read a file aloud (zero context tokens -- disk straight to voice)
claude-tts speak --from-file ~/vault/tmp/report.md
claude-tts speak --from-file ~/vault/tmp/report.md --preview  # See what would be spoken

# Broadway auditions - cycle through voices interactively
claude-tts audition                              # All voices
claude-tts audition --voice en_US-libritts_r-medium --speakers 20
```

## Project Structure

```
src/claude_code_tts/
  __init__.py              # Version only
  cli.py                   # argparse entry point, all subcommand handlers
  config.py                # Config loading, session.d helpers, migration
  session.py               # get_session_id() - PROJECT_ROOT -> folder lookup
  audio.py                 # Piper/Kokoro/afplay backends, tts_speak()
  filter.py                # Text filter (filter_text for responses, filter_document for files)
  daemon.py                # Queue daemon (pause/resume, heartbeat)
  state.py                 # The daemon's files on disk: playback.json, heartbeat, pid, lock, restart markers; the only reader and writer
  msgqueue.py              # The queue directory: scan, order, age, trim, PauseLedger, control messages; the only module that names it
  ledger.py                # The voice ledger: every reply a hook accepted, in full and before the filter, plus the daemon's outcome per id; append only
  bridge.py                # Opt-in loopback HTTP bridge (browser pages -> queue, timing marks)
  speakerline.py           # What a session says when it takes the floor: speaker_lines rules from config, the shipped "rooms" set
  outputdevice.py          # Which device the Mac plays through, from system_profiler; the daemon's poll thread and the status line's words
  meeting.py               # The meeting hold: which apps have the microphone, from Core Audio; the daemon's poll thread holds every voice while one does
  volume.py                # The Mac's output volume, raised for one summon and put back after; a left-over raise undone at start
  reel.py                  # The TLDL reel: what a person's hold kept, noted per hold; a minute of the plays when one is due
  roomvoice.py             # A room's one voice switch: the session mute, the hold's let list kept in step, read back with every reason
  mutes.py                 # Every mute in mutes.d, written by one authority: in-process on the daemon's machine, else queued for the daemon
  render.py                # `claude-tts render`: the job directory, the clip (afconvert AAC) and its card, the prune; the only module that names render/
  install.py               # Installer (hooks, voices, service)
  piper_pins.py            # SHA-256 of every Piper voice file at one piper-voices commit; generated, refused on mismatch
  trust.py                 # `claude-tts verify`: installed voices vs pins, distrusted CA roots by fingerprint, venv certifi
  signature.py             # Voice signatures: tolerant shape of a WAV, compared with tolerances, not by ear
  release.py               # Release: preflight, gate, signed tag with notes, push, verify on GitHub
  sherpa_speak.py          # sherpa-onnx worker, run by its isolated venv's Python
  mlx_speak.py             # mlx-audio worker, run by its isolated venv's Python (Apple silicon)
  mlx_catalog.py           # Curated mlx models with licenses checked on Hugging Face
hooks/
  speak-response.sh        # Thin shim -> claude-tts speak --from-hook
  speak-intermediate.sh    # Gate: exits 0 with no Python start where the CLI would speak nothing (no new lines or text, muted, disabled), else exec claude-tts speak --from-hook
  play-sound.sh            # Sound effects hook
  prompt-submitted.sh      # UserPromptSubmit -> claude-tts supersede --from-hook (silent, never blocks)
commands/tts-*.md          # Slash command definitions (call claude-tts CLI)
scripts/
  commit-feature.sh        # Commit helper: version bump + change in one commit, -F body, no tag
  check-version.sh         # Version consistency checker
  up.py                    # `just up`: rebuild, install, restart, verify, log to .logs/just/
  gate.py                  # `just gate` and the git hooks: lint, mypy, ty, version, tests [, build]
  test-audit.py            # `just test-audit`: per-test mutation audit, which tests would notice a change
  sleep-race-check.py      # gate and `just lint`: a fixed sleep before an assert in a test; wait with tests/loop_passes.py
  pin-piper-voices.py      # Regenerates piper_pins.py from Hugging Face (LFS sha256, blob id cross-check); run on purpose
  voice-signatures.py      # `just voices-capture|spread|verify`: does the real speech path still sound the same
  build-check.sh           # `just build`: wheel + cold-install proof
  tts-builder.py           # Voice builder TUI (Textual, standalone)
docs/
  voice-notes.md           # Voice compatibility knowledge base
  hotkey-setup.md          # Pause/resume hotkey setup guide
  http-bridge.md           # HTTP bridge contract (routes, marks, threat model)
  speaker-lines.md         # The speaker_lines rules: config shape, fields, the shipped sets, the upgrade
  voice-card.md            # The per-session voice card a status line reads: path, fields, freshness, how a reader finds its session
  mlx-backend.md           # mlx-audio backend: enable, pull, persona keys, speed rule, licenses
  render.md                # `claude-tts render`: a room's words as a clip for a poster; path, card fields, exit codes, bounds
  what-and-why.md          # What the system does and why, with no how; the fixed points for any redesign
```

## Config Files

```
~/.claude-tts/config.json  # Main config (mode, personas, sessions)
~/.claude/settings.json    # Hook registration (needs matcher: "*")
```

## Adding New Features

When adding a new `/tts-*` command:
1. Add the handler function `cmd_newcmd()` in `cli.py`
2. Wire the subparser in `cli.py`'s `main()` function
3. Create `commands/tts-newcmd.md` that calls `claude-tts newcmd $ARGUMENTS`
4. Add `"tts-newcmd.md"` to the `MANIFEST["commands"]` list in `install.py`
5. Run `claude-tts release --check` to verify

## Debugging

```bash
tail -f ~/.claude-tts/debug.log       # Hook debug log (shared with the daemon dir)
claude-tts daemon logs --follow      # Daemon log
claude-tts daemon stats              # Digest: messages, queue-to-first-audio latency, pauses (and missed starts: a Handy recording saved with no start the mic watcher saw, one WARN each), log noise
claude-tts ledger --last 20          # What this session's hooks were asked to speak, in full, and what the daemon did with each
claude-tts status                    # Quick status: mute, pause, daemon, heartbeat age, queue depth
```

## Code Style

- Python: 3.10+, type hints, zero runtime dependencies (stdlib only)
- No emojis in output

## Commit Workflow (IMPORTANT)

**Every commit must include a version bump.** Follow strict SemVer:

| Commit Type | Version Bump | Example |
|-------------|--------------|---------|
| `feat:` | MINOR | 5.8.0 → 5.9.0 |
| `fix:` | PATCH | 5.8.0 → 5.8.1 |
| `docs:` | PATCH | 5.8.0 → 5.8.1 |
| `chore:` | PATCH | 5.8.0 → 5.8.1 |
| `refactor:` | PATCH | 5.8.0 → 5.8.1 |
| `perf:` | PATCH | 5.8.0 → 5.8.1 |
| `test:` | PATCH | 5.8.0 → 5.8.1 |
| BREAKING CHANGE | MAJOR | 5.8.0 → 6.0.0 |

Use the helper script. It bumps, stages everything (`git add -A`) and commits in one go. It does not tag:
`just release` makes the signed tag.
```bash
# New feature (bumps minor)
./scripts/commit-feature.sh feat "add pause/resume toggle"

# fix, docs, chore, refactor, perf, test (bump patch)
./scripts/commit-feature.sh fix "handle empty queue gracefully"

# The body (why, trailers) from a file; -y skips the prompt, required without a terminal
./scripts/commit-feature.sh -y -F body.txt fix "handle empty queue gracefully"
```

Then push: `git push`. To publish a release, `just release` (or `claude-tts release`): it runs the
gate, creates a signed annotated tag `v<version>` on HEAD whose subject is `v<version> - <summary>` and
whose body is the commit body (trailers dropped), pushes main and the tag, and waits for `release.yml`
to publish. It refuses unless the `ci` run for HEAD's exact commit on GitHub completed with success,
so push main and let ci finish first (9.62.0). `--notes "summary\nbody"` overrides the text,
`--check` rehearses. Do not hand-roll tags.

**Why this matters:** The version must reflect the exact state of the repo. Every commit changes the repo, so every commit needs a version bump.

**If you forget:** `claude-tts release --check` (which runs `scripts/check-version.sh`) fails. Amend
your commit to include the bump. The version lives in one place, `src/claude_code_tts/__init__.py`;
pyproject reads it at build time (hatch dynamic version) and the installer imports it.

## Testing Changes (IMPORTANT)

`just ci` runs exactly what GitHub Actions runs: lint (ruff), type checks (mypy and ty), version
check, tests, wheel build with a cold install. `just gate` runs the same through `scripts/gate.py` with
real exit codes, and `just hooks` installs it as the pre-commit (fast) and pre-push (full) hook. Run
`just hooks` once per clone. Never judge a check through a pipe (`pytest | tail`): the pipe's exit
code wins and a failure disappears, which is how a flaky test once reached a signed commit. A test that sleeps a fixed time and then
asserts what a thread did is a bet on the runner's load: `scripts/sleep-race-check.py` refuses it, and
`tests/loop_passes.py` waits for the event or for passes of the daemon loop instead; a sleep that is
a real deadline carries `# sleep-ok: <why>`. `just test-audit` answers a different question: which tests
would notice a one-line change to the source. It mutates every covered line and runs each mutant
against the tests that cover it; the tests that never kill anything are listed for a reader to
judge (9.32.2 pruned 42 that re-implemented the logic they claimed to test). Voice signatures answer a third: does it still sound the
same. `tests/signatures/pipeline/` holds committed signatures of what the speech path produces
from a fake engine (regenerate on purpose with `UPDATE_SIGNATURES=1`, read the diff); on the
machine with the engines, `just voices-capture`, `voices-spread` and `voices-verify` baseline the
real voices from the daemon's own speech history and fail on drift. docs/redesign-10.md is the
10.x plan and the list of open decisions. 

Recipes the operator runs on the daemon's machine (`up`, `timeline`, `release`, `voices-*`,
`playpen`) use only `python3` and this checkout on `PYTHONPATH`, never `uv run` or `.venv`: a uv
config that forbids source builds cannot build the project, and `uv run` recreates `.venv` inside a
checkout a sandbox may share (both happened on 2026-09-30). `tests/test_justfile_host_recipes.py`
enforces the list. A recipe the room cannot execute is not tested until the operator has run it;
hand over the `--help` form first. The interpreter itself comes from `scripts/host-python.sh`: the one
behind the installed `claude-tts` tool, else the newest 3.10+ on the PATH. `just up` installs the
tool on Python 3.14 when the machine can supply it (Homebrew: `brew install python@3.14`) and falls
back to what uv finds; the timeline line's `py=` field says which one the daemon runs on. `just up` is the operator side: it rebuilds, installs,
restarts the daemon, verifies the heartbeat, writes the full output of the run to
`.logs/just/up-<time>-<git ref>.log`, and appends one line (time, version, git ref, branch, daemon,
the hatchling that built it, bridge and mic state, run file) to `.logs/just/timeline.log`, which `just timeline` prints. The
directory is gitignored and lives in the checkout, so a sandbox sharing the working tree can read
what the host is running without asking; `CLAUDE_TTS_UP_LOGDIR` moves it for a deploy clone no
sandbox shares. Every log is opened with no symlink followed, at the file or at its directory, and
a log that is not a plain file with one link refuses the run. With a release signer pinned
(`CLAUDE_TTS_UP_SIGNER`, or the `release-signer` file, both outside the checkout), `--if-changed`
deploys a tag only when `git verify-tag` names that exact key: a good signature from another key in
the keyring holds, and every timeline line says `signer=pinned` or `signer=unpinned`.
`tests/test_up_trust.py` runs real gpg with two keys to prove it. `just --list` shows the rest (`PY=3.14 test`,
`cov`, `e2e`, `fmt`). Install just with `brew install just` or `uv tool install rust-just`.

CI (`.github/workflows/ci.yml`) pins every action to a commit SHA, runs with a read-only token, and
publishes nothing. Releases (`release.yml`) are created only for tags that verify against the
maintainer key in `.github/maintainer-key.asc`. Keep it that way.

**Always rebuild the CLI and run the installer to deploy changes.**

```bash
# After making changes, rebuild CLI + deploy hooks/commands:
uv tool install . --force --build && claude-tts-install --upgrade

# To verify what would be updated without changing anything:
claude-tts-install --check
```

**Why this matters:** The `claude-tts` binary is built from source by `uv tool install`. Code changes in `src/` don't take effect until the binary is rebuilt. The installer then deploys hook shims and slash commands to `~/.claude/`.
