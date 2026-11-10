# claude-checkpoint-reader

A second pair of eyes on long Claude Code sessions, for about a cent a check.

Every 10 tool calls, a hook starts a cheap background reader (Haiku, through `claude -p`) that reads what your
session has done so far and may send back **one short question**: a broken result the session worked around without
asking why, a claim its own output does not support, a symptom silenced instead of fixed, or a lead it walked past.
The question reaches the session as context at its next tool call. The session never waits for the reader, and most
checkpoints send nothing.

Example notes it sent in real sessions:

> The subagent test can't fail. After the OFF run no state exists, so the 'not glob' clause is never evaluated and
> only out == '' is checked. It never checks for a launch. Assert no 'launch' event for agent_id calls.

> The brief says notes 2-3 'are read if the first is acted on', but checkpoint.py delivers only notes[0] and discards
> the rest after logging n_notes. Should the hook pass the others on, or should the brief stop saying so?

## Cost and speed

Measured over 1,202 runs on one machine (Haiku 5.5, high effort):

- **About $0.0075 per run** (median, API list-price equivalent), about $1.20 a day of heavy use.
- **About 24 seconds per run**, almost all of it the reader's own thinking: run time rises 4.6 ms per output token
  (r = 0.99), and thinking is a median 95% of each run's output tokens (middle half of runs: 92–96%). A note arrives a median of 3 tool calls
  after the step it judged. Set `CHECKPOINT_EFFORT=medium` or `low` for faster, possibly shallower, notes.

## Install

Needs `python3` and `claude` on your `PATH`.

```sh
git clone https://github.com/declanbx/claude-checkpoint-reader && cd claude-checkpoint-reader
bash install.sh                     # every project: adds a PostToolUse hook to ~/.claude/settings.json
bash install.sh --project /path     # one project: /path/.claude/settings.json
bash install.sh --uninstall         # remove it (add --project /path for a project install)
```

The scripts are copied to `~/.claude/checkpoint-reader/`; the previous settings file is kept as
`settings.json.ckpt-bak`. Restart open sessions afterwards.

## Settings

Environment variables, read at every call (put them in the `env` block of your settings to make them stick):

| variable | default | |
|---|---|---|
| `CHECKPOINT_CADENCE` | `10` | tool calls between checkpoints |
| `CHECKPOINT_MODEL` | `haiku` | the reader's model |
| `CHECKPOINT_EFFORT` | `high` | the reader's effort; lower answers sooner |
| `CHECKPOINT_BRIEF` | `brief.md` beside the scripts | your own instructions for the reader |
| `CHECKPOINT_KINDS` | `method,unverified,overreach,shortcut,lead` | the note kinds your brief defines (comma-separated) |
| `CHECKPOINT_STATE` | `state/` beside the scripts | per-session state and logs |
| `CHECKPOINT_KEEP_DAYS` | `30` | a session's state is cleared once its newest file is this old (checked once a day; `0` keeps everything) |
| `CHECKPOINT_PRUNE_CMD` | unset | a command given the old files as arguments, to move them to a trash or quarantine folder instead of deleting them |
| `CHECKPOINT_OFF` | unset | set it to switch the hook off (the reader sets it for its own session) |

## How it works

- `checkpoint.py` runs after every tool call. It counts the main conversation's tool calls in the session transcript
  (incrementally, from where it last stopped), launches the reader every `CHECKPOINT_CADENCE` calls, and hands over the
  first note of any finished checkpoint as `additionalContext`. Subagents' calls are ignored.
- `checkpoint_reader.py` builds a packet from the transcript: your first message (the task), one line per earlier step,
  your later messages (marked `[user message]`, so a correction or change of plan is not mistaken for a problem), the
  steps since the last checkpoint in full (long inputs and outputs trimmed), and its earlier notes, each marked
  DELIVERED or NOT DELIVERED. Only delivered notes count toward its limit of two notes about any one thing. It runs `claude -p --safe-mode --tools ""` with `brief.md` as the system prompt and a JSON schema for up to
  three notes, from an empty folder, so it loads no CLAUDE.md, plugins, hooks or MCP servers and can only read.
- `brief.md` says what to look for (five kinds: method, unverified, overreach, shortcut, lead) and how to say it:
  silence by default, questions not assertions, at most 50 words, no outside knowledge, and at most two notes about
  any one thing per session. Only the first note of a checkpoint is delivered; the rest are logged, and the reader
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
python3 test_checkpoint.py     # 30 checks, no model calls (the reader runs in a dry mode)
```

MIT licence. Not affiliated with Anthropic.
