# claude-checkpoint-reader

A second pair of eyes on long Claude Code sessions.

Every 10 to 15 tool calls, a hook starts a background reader (a small model, through `claude -p`) that reads what your
session has done so far and may send back **one short question**: a broken result the session worked around without
asking why, a claim its own output does not support, a symptom silenced instead of fixed, or a lead it walked past.
The question reaches the session as context at its next tool call. The session never waits for the reader.

Example notes it sent in real sessions:

> The subagent test can't fail. After the OFF run no state exists, so the 'not glob' clause is never evaluated and
> only out == '' is checked. It never checks for a launch. Assert no 'launch' event for agent_id calls.

> The brief says notes 2-3 'are read if the first is acted on', but checkpoint.py delivers only notes[0] and discards
> the rest after logging n_notes. Should the hook pass the others on, or should the brief stop saying so?

## Two readers

Pick one at install (`--reader haiku` or `--reader sonnet`). Both read the same 60 checkpoints, drawn at random from real
sessions on one machine, with the brief in this repo. A third model (Opus 5.5), not told which reader wrote what, checked
every note against the session's log (one checkpoint could not be graded):

| | `haiku` (default) | `sonnet` |
|---|---|---|
| model and effort | Haiku 5.5, high | Sonnet 5.6, low |
| checks every | 10 tool calls | 15 tool calls |
| sent a note | 53 of 60 checks | 21 of 60 checks |
| notes right and worth having | 15 of 52 | 19 of 20 |
| notes with a wrong statement about the log | 18 of 52 | 1 of 20 |
| time per check, median | 18 s | 7 s |
| cost per check, median (API list price) | $0.006 | $0.09 |

- **`sonnet`** interrupts less and is usually right when it does. Even at its wider spacing it costs 7 to 10 times as much.
- **`haiku`** is close to free, but most of its notes in this test were wrong, already handled or trivial.
- **`sonnet` misses more broken steps.** In a separate test on 16 audited runs, with a longer brief, it flagged 15 of 92 failed
  or degenerate steps against 31 for `haiku`. More often than not it had noticed the failure and sent nothing.
- **Sonnet 5.6's safeguards flag some harmless checks**, mostly on biology-related work: 3% to 7% of
  checks in our tests (4 of the 60 above), and most checks of a few sessions. The `sonnet` reader lets Claude Code answer
  those with another model, for the reader's own run only; the table counts those answers as `sonnet`'s.

Longer sessions cost more per check, and Haiku 5.5 costs five times more per token once a check passes 100,000 tokens.

## Install

Needs `python3` and `claude` on your `PATH`.

```sh
git clone https://github.com/declanbx/claude-checkpoint-reader && cd claude-checkpoint-reader
bash install.sh                     # every project: adds a PostToolUse hook to ~/.claude/settings.json
bash install.sh --reader sonnet     # the same with the Sonnet reader; run again with --reader haiku to switch back
bash install.sh --project /path     # one project: /path/.claude/settings.json
bash install.sh --uninstall         # remove it (add --project /path for a project install)
```

The scripts are copied to `~/.claude/checkpoint-reader/`; the previous settings file is kept as
`settings.json.ckpt-bak`. Restart open sessions afterwards. Installing again without `--reader` keeps the reader you had.

## Settings

Environment variables, read at every call (put them in the `env` block of your settings to make them stick):

| variable | default | |
|---|---|---|
| `CHECKPOINT_READER` | `haiku` | `haiku` or `sonnet`; beats the choice made at install |
| `CHECKPOINT_CADENCE` | the reader's: `10` or `15` | tool calls between checkpoints |
| `CHECKPOINT_MODEL` | `claude-haiku-5-5` or `claude-sonnet-5-6` | the reader's model (set it if your provider uses other model ids) |
| `CHECKPOINT_EFFORT` | `high` or `low` | the reader's effort; lower answers sooner |
| `CHECKPOINT_LOOK` | unset, or `broken,moved_past` for `sonnet` | short questions the reader must answer before it writes a note; at low effort a model skips what it is not made to answer. Explain them in your brief, between `<!-- look -->` and `<!-- /look -->` lines, which are sent only when this is set |
| `CHECKPOINT_SETTINGS` | unset, or `{"switchModelsOnFlag": true}` for `sonnet` | JSON passed to `claude --settings` for the reader's own run |
| `CHECKPOINT_BRIEF` | `brief.md` beside the scripts | your own instructions for the reader |
| `CHECKPOINT_KINDS` | `method,unverified,overreach,shortcut,lead` | the note kinds your brief defines (comma-separated) |
| `CHECKPOINT_WIDEN` | unset | note kinds that point the session somewhere new, in priority order. Set, a checkpoint delivers the best of these and the first other note, so up to two |
| `CHECKPOINT_RUN_CHARS` | `3000` | characters kept of each command's or script's output in the latest steps |
| `CHECKPOINT_STATE` | `state/` beside the scripts | per-session state and logs |
| `CHECKPOINT_KEEP_DAYS` | `30` | a session's state is cleared once its newest file is this old (checked once a day; `0` keeps everything) |
| `CHECKPOINT_PRUNE_CMD` | unset | a command given the old files as arguments, to move them to a trash or quarantine folder instead of deleting them |
| `CHECKPOINT_OFF` | unset | set it to switch the hook off (the reader sets it for its own session) |

## How it works

- `checkpoint.py` runs after every tool call. It counts the main conversation's tool calls in the session transcript
  (incrementally, from where it last stopped), launches the reader every `CHECKPOINT_CADENCE` calls, and hands over the
  first note of any finished checkpoint (two with `CHECKPOINT_WIDEN`) as `additionalContext`. Subagents' calls are ignored.
- `checkpoint_reader.py` builds a packet from the transcript: your first message (the task), one line per earlier step,
  your later messages (marked `[user message]`, so a correction or change of plan is not mistaken for a problem), the
  steps since the last checkpoint in full (long inputs and outputs trimmed), and its earlier notes, each marked
  DELIVERED or NOT DELIVERED. Only delivered notes count toward its limit of two notes about any one thing. It runs `claude -p --safe-mode --tools ""` with `brief.md` as the system prompt and a JSON schema for up to
  three notes, from an empty folder, so it loads no CLAUDE.md, plugins, hooks or MCP servers and can only read.
- `brief.md` says what to look for (five kinds: method, unverified, overreach, shortcut, lead) and how to say it:
  silence by default, questions not assertions, at most 50 words, no outside knowledge, and at most two notes about
  any one thing per session. By default only the first note of a checkpoint is delivered; the rest are logged, and the reader
  may send one of them first at a later checkpoint if it still applies.
- Safe under parallel tool calls: each session's state is read and written under a lock and replaced by rename, so two
  simultaneous calls never launch two readers or read a half-written file. A session that has no transcript (a
  headless run with session persistence off) is skipped after three calls, with one line in its log. A session the hook
  first sees late (resumed, or its state lost) gets only its last two checkpoints' worth of steps in full.

Each run's full result (including Claude Code's own cost figure) and a per-session log are in the state folder.

## Privacy

The reader sends your session's steps (commands, file contents it wrote, tool output, trimmed) to the model under
your own Claude account, as your session already does. Nothing goes anywhere else.

## Tests

```sh
python3 test_checkpoint.py     # 51 checks, no model calls (a stand-in answers for claude)
```

MIT licence. Not affiliated with Anthropic.
