#!/usr/bin/env python3
"""claude-checkpoint-reader: a second pair of eyes on long Claude Code sessions.

A PostToolUse hook. Every CHECKPOINT_CADENCE main-conversation tool calls it launches a background reader
(checkpoint_reader.py: Haiku at high effort through `claude -p`) that reads what the session has done so far and may
send back one short question. The question is handed to the session as context at its next tool call. The session
never waits for the reader.

Settings, read from the environment at every call:
  CHECKPOINT_CADENCE  tool calls between checkpoints (default 10)
  CHECKPOINT_STATE    folder for per-session state (default: state/ beside this file)
  CHECKPOINT_OFF      set to anything to switch the hook off; the reader sets it for its own session, so it never
                      checks itself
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
CADENCE = int(os.environ.get("CHECKPOINT_CADENCE") or 10)
MISSING_LIMIT = 3          # calls with no transcript, and none counted yet, before the session is declined
MSG = "Checkpoint note (automatic; a separate reader looked at your steps up to call #{cp}): {note}"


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
    """The first note of the earliest finished checkpoint not yet handed over, or None."""
    done = set(st["delivered"])
    for cp in sorted(c for c in st["launched"] if c not in done):
        f = STATE / f"{sid}.cp{cp:03d}.json"
        if not f.exists():
            continue                                  # its reader is still running
        r = load(f) or {"is_error": True, "error": "unreadable result file"}
        st["delivered"].append(cp)
        notes = (r.get("structured_output") or {}).get("notes") or []
        if notes:
            n0 = notes[0]
            log(sid, event="deliver", cp=cp, kind=n0.get("kind"), calls=n0.get("calls"), note=n0.get("note"),
                n_notes=len(notes), at_call=st.get("calls"), reader_s=r.get("_wall_s"))
            return MSG.format(cp=cp, note=n0.get("note", ""))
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
            log(sid, event="launch", cp=n, prev=prev)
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
