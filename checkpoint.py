#!/usr/bin/env python3
"""claude-checkpoint-reader: a second pair of eyes on long Claude Code sessions.

A PostToolUse hook. Every CHECKPOINT_CADENCE main-conversation tool calls it launches a background reader
(checkpoint_reader.py, a model run through `claude -p`) that reads what the session has done so far and may send back
one short question. The question is handed to the session as context at its next tool call. The session
never waits for the reader.

Two readers to choose from, by CHECKPOINT_READER or `checkpoint.py --reader NAME` in the hook's command (the variable wins):
  haiku   Haiku 5.5 at high effort, every 10 calls (the default)
  sonnet  Sonnet 5.6 at low effort, every 15 calls: fewer notes, more of them right, at several times the cost
A choice only fills in settings you have not set yourself (READERS below).

Settings, read from the environment at every call:
  CHECKPOINT_CADENCE  tool calls between checkpoints (default: the reader's, 10 or 15)
  CHECKPOINT_STATE    folder for per-session state (default: state/ beside this file)
  CHECKPOINT_OFF      set to anything to switch the hook off; the reader sets it for its own session, so it never
                      checks itself
  CHECKPOINT_WIDEN    note kinds that widen the session's view, in priority order, comma-separated (e.g.
                      circling,salience,depth). Set: each checkpoint hands over the best widening note AND the first
                      other note (at most two). Unset: only the checkpoint's first note, as before.
The reader's own settings are listed in checkpoint_reader.py.

Parallel tool calls fire this hook at the same moment. Each session's state is therefore read and written under a
lock, and written to a temporary file that is then renamed into place, so two hooks never launch two readers for one
checkpoint, never lose a delivery, and never read a half-written file. A session whose transcript does not exist
(a headless run with session persistence switched off) is declined after a few calls, with one line in its log.
"""
import json, os, subprocess, sys, time
from pathlib import Path

try:
    import fcntl
except ImportError:                                   # Windows: no lock, so parallel calls may launch a reader twice
    fcntl = None

HOOKS = Path(__file__).resolve().parent
STATE = Path(os.environ.get("CHECKPOINT_STATE") or HOOKS / "state")
# Models are pinned: an alias moves to a newer model without notice, and each reader was tested on this one.
READERS = {
    "haiku": {"CHECKPOINT_MODEL": "claude-haiku-5-5", "CHECKPOINT_EFFORT": "high", "CHECKPOINT_CADENCE": "10"},
    # At low effort Sonnet skips a question it is not made to answer (LOOK), and its safeguards flag some harmless checks,
    # which Claude Code can hand to another model (SETTINGS).
    "sonnet": {"CHECKPOINT_MODEL": "claude-sonnet-5-6", "CHECKPOINT_EFFORT": "low", "CHECKPOINT_CADENCE": "15",
               "CHECKPOINT_LOOK": "broken,moved_past", "CHECKPOINT_SETTINGS": '{"switchModelsOnFlag": true}'},
}
if __name__ == "__main__" and "--reader" in sys.argv[1:-1]:
    os.environ.setdefault("CHECKPOINT_READER", sys.argv[sys.argv.index("--reader") + 1])   # the reader process inherits it
READER = (os.environ.get("CHECKPOINT_READER") or "haiku").strip().lower()
if READER not in READERS:
    print(f"CHECKPOINT_READER={READER}: no such reader ({', '.join(READERS)}); using haiku", file=sys.stderr)
    READER = "haiku"


def setting(name):
    """A setting from the environment, else the chosen reader's own value, else ""."""
    return os.environ.get(name) or READERS[READER].get(name, "")


CADENCE = int(setting("CHECKPOINT_CADENCE"))
MISSING_LIMIT = 3          # calls with no transcript, and none counted yet, before the session is declined
MSG = "Checkpoint note (automatic; a separate reader looked at your steps up to call #{cp}): {note}"
WIDEN = [k.strip() for k in (os.environ.get("CHECKPOINT_WIDEN") or "").split(",") if k.strip()]


def pick(notes, widen=None):
    """Indices of the notes to hand over: with widening kinds set, the best widening note (by their order) and the
    first other note; unset, the first note only. The choice is made here, not by the reader, which did not keep to
    an ordering written in its brief (2026-12-05 replay)."""
    widen = WIDEN if widen is None else widen
    if not notes:
        return []
    if not widen:
        return [0]
    w = sorted((i for i, n in enumerate(notes) if n.get("kind") in widen), key=lambda i: widen.index(notes[i]["kind"]))[:1]
    c = [i for i, n in enumerate(notes) if n.get("kind") not in widen][:1]
    return sorted(w + c)


def count_calls(tpath, st):
    """Main-conversation tool_use blocks in the transcript, read from the byte offset where the last count stopped."""
    off, n = st.get("offset", 0), st.get("calls", 0)
    if off > os.path.getsize(tpath):                  # the transcript was rewritten: count it again from the start
        off, n = 0, 0
    with open(tpath, "rb") as f:
        f.seek(off)
        data = f.read()
    end = data.rfind(b"\n") + 1
    for raw in data[:end].splitlines():
        try:
            e = json.loads(raw)
            if e.get("type") == "assistant" and not e.get("isSidechain"):
                content = (e.get("message") or {}).get("content")
                n += sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_use") \
                    if isinstance(content, list) else 0
        except Exception:
            continue
    st["offset"], st["calls"] = off + end, n
    return n


def log(sid, **kw):
    with open(STATE / f"{sid}.cp.log", "a") as f:
        f.write(json.dumps({"t": round(time.time(), 1), **kw}) + "\n")


def load(path):
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(path, obj):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


def result_cps(sid):
    """Checkpoint numbers that have a result file for this session."""
    out = []
    for f in STATE.glob(f"{sid}.cp[0-9]*.json"):
        tail = f.name[len(sid) + 3:-len(".json")]
        if tail.isdigit():
            out.append(int(tail))
    return sorted(out)


def deliver(sid, st):
    """The picked notes (pick()) of the earliest finished checkpoint not yet handed over, or None. Which notes went is
    recorded in st["sent"], so the next reader can mark each earlier note DELIVERED or NOT DELIVERED."""
    done = set(st["delivered"])
    for cp in sorted(c for c in st["launched"] if c not in done):
        f = STATE / f"{sid}.cp{cp:03d}.json"
        if not f.exists():
            continue                                  # its reader is still running
        r = load(f) or {"is_error": True, "error": "unreadable result file"}
        st["delivered"].append(cp)
        notes = (r.get("structured_output") or {}).get("notes") or []
        if notes:
            idx = pick(notes)
            st.setdefault("sent", {})[str(cp)] = idx
            for i in idx:
                log(sid, event="deliver", cp=cp, kind=notes[i].get("kind"), calls=notes[i].get("calls"),
                    note=notes[i].get("note"), n_notes=len(notes), at_call=st.get("calls"), reader_s=r.get("_wall_s"))
            return "\n\n".join(MSG.format(cp=cp, note=notes[i].get("note", "")) for i in idx)
        log(sid, event="silent", cp=cp, error=r.get("error") if r.get("is_error") else None, reader_s=r.get("_wall_s"))
    return None


def run(d):
    """Handle one PostToolUse payload. Returns the note to hand the session now, or None."""
    if d.get("agent_id"):                             # a subagent's call: the main conversation only
        return None
    tpath = str(d.get("transcript_path") or "")
    sid = str(d.get("session_id") or "nosession")
    STATE.mkdir(parents=True, exist_ok=True)
    sf = STATE / f"{sid}.cp.json"
    with open(STATE / f"{sid}.cp.lock", "a") as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)          # released when the file closes, or if this process dies
        st = load(sf)
        st.setdefault("last_cp", 0)
        st.setdefault("delivered", [])
        if "launched" not in st:                      # new, or written by an older version: find its checkpoints once
            st["launched"] = sorted(set(result_cps(sid)) | ({st["last_cp"]} if st["last_cp"] else set()))
        if not tpath or not os.path.exists(tpath):
            st["missing"] = st.get("missing", 0) + 1
            if st["missing"] > MISSING_LIMIT:
                return None                           # already declined or already logged: nothing more to do
            if st.get("calls"):
                if st["missing"] == 1:
                    log(sid, event="transcript_missing", path=tpath[:200])
            elif st["missing"] == MISSING_LIMIT:
                log(sid, event="no_transcript", path=tpath[:200])   # declined: there is nothing to read
            save(sf, st)
            return None
        st.pop("missing", None)
        try:
            count_calls(tpath, st)
        except Exception as e:
            log(sid, event="count_error", error=str(e)[:200])
        out = deliver(sid, st)
        n = st.get("calls", 0)
        if n >= st["last_cp"] + CADENCE:
            # A session first seen late (resumed, or its state lost) has every call since #0 waiting. Only the last
            # two cadences go to the reader in full; the earlier calls still reach it as one line each.
            prev = max(st["last_cp"], n - 2 * CADENCE)
            with open(STATE / "_reader.log", "a") as rl:
                subprocess.Popen([sys.executable, str(HOOKS / "checkpoint_reader.py"), sid, tpath, str(n), str(prev)],
                                 stdout=rl, stderr=subprocess.STDOUT, start_new_session=True)
            log(sid, event="launch", cp=n, prev=prev, model=setting("CHECKPOINT_MODEL"))
            st["launched"].append(n)
            st["last_cp"] = n
        save(sf, st)
    return out


def main():
    if os.environ.get("CHECKPOINT_OFF"):
        return
    try:
        d = json.load(sys.stdin)
    except Exception:
        return
    out = run(d)
    if out:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": out}}))


if __name__ == "__main__":
    main()
