# Render: a room's words as an audio file

`claude-tts render` turns a text file into an audio clip in the room's own voice. The daemon makes
the clip and never plays it. Use it when the words go somewhere other than the Mac's speakers:
a poster that sends a write-up to Slack with its audio attached, for example.

```bash
claude-tts render --from-file work/<room>/outbox/<id>.txt --id <id>   # prints the clip's path
claude-tts render --done <id>                                         # delete it once used
```

## What it does

1. The CLI reads the file (1 MB at most) and filters it as a hook filters a reply
   (`filter_text`: markdown marks, long code blocks, bare paths and tool narration go). Then it
   writes one row to the room's voice ledger
   (`event: render`) with the whole text from before the filter, and one job to
   `~/.claude-tts/render/queue/`.
2. The daemon makes the clip one chunk per pass of its loop. A chunk is a sentence, or 400
   characters of a longer one, cut between words. Between two chunks the loop plays what is
   queued, reads the hold and beats its heartbeat, so a long clip never stops the voices
   (9.99.1). When nothing is queued the passes come back to back. Nothing that holds a voice
   holds a render, because a render makes no sound: a person's hold, a pause, a call, a recording and the
   room's mute all let it through. It speaks the text in the room's persona (voice, tone,
   `pronounce`), with no speaker line and no sound before it.
3. The clip is written to `~/.claude-tts/render/<room>/<id>.m4a` (AAC, mono, 64 kbit/s, from
   `afconvert`). Where `afconvert` is missing, as on any machine but a Mac, it is
   `<id>.wav`. `<id>.json` sits beside the clip.
4. The daemon writes the outcome to the room's ledger: `rendered`, `failed`, or `dropped`
   (`stale` for a job older than the keep window, `empty`). The CLI waits for it (`--wait`,
   120 s) and prints the clip's path.

`~/.claude-tts` is the same directory in a sandbox and on the Mac, so the path the CLI prints
can be opened from either side.

## The card: `<id>.json`

| Field | Meaning |
|-------|---------|
| `id` | The render id, the clip's file name without its suffix |
| `ledger_id` | The id of this render in the room's voice ledger |
| `session_id`, `project` | The room |
| `persona`, `voice` | Who spoke, and the voice that was used (`(fallback)` when the spare stood in) |
| `text` | The words spoken, after the filter |
| `file`, `format` | The clip's file name; `aac` or `wav` |
| `bytes`, `duration_s` | Size, and length at rate 1 |
| `playback_rate` | The rate the room is heard at. Personas that set speed at playback (`speed_method: playback`, the usual one on a Mac) make a clip at the voice's own pace. Play it at this rate to hear the room's speed. A persona that sets speed in synthesis gives 1 |
| `created_at` | Epoch seconds |

## Exit codes

`render`: 0 the clip is made and its path printed; 1 failed, dropped, no daemon, or the wait ran
out (the job stays queued and is made later); 2 usage (no file, no id, an id that is not a
file name, a file over 1 MB). `--wait 0` queues the job and exits 1, because a queued job is
not a clip yet. `--done ID`: 0 deleted, 1 nothing was there.

An id is 1 to 128 of letters, digits, `.`, `_` and `-`. It cannot start with a dot or hold `..`.
Rendering an id again replaces its clip.

## Bounds

The daemon prunes the clips every time it renders one. It removes clips older than
`render_keep_hours` (24) first. Then it removes the oldest until the rest add up to less than
`render_max_mb` (200). It never removes the clip it just made. A clip's card goes with it, and
the daemon log has one line for each prune that removed anything. A caller that has posted its
clip should run `--done` at once and not wait for the prune.
