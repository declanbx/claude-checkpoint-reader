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
"""
import json, os, subprocess, sys, time
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
STATE = Path(os.environ.get("CHECKPOINT_STATE") or HOOKS / "state")
CADENCE = int(os.environ.get("CHECKPOINT_CADENCE") or 10)
MSG = "Checkpoint note (automatic; a separate reader looked at your steps up to call #{cp}): {note}"


def count_calls(tpath, st):
    """Main-conversation tool_use blocks in the transcript, read from the byte offset where the last count stopped."""
    off, n = st.get("offset", 0), st.get("calls", 0)
    with open(tpath, "rb") as f:
        f.seek(off)
        data = f.read()
    end = data.rfind(b"\n") + 1
    for raw in data[:end].splitlines():
        try:
            e = json.loads(raw)
        except Exception:
            continue
        if e.get("type") == "assistant" and not e.get("isSidechain"):
            n += sum(1 for b in e["message"].get("content", []) or [] if b.get("type") == "tool_use")
    st["offset"], st["calls"] = off + end, n
    return n


def log(sid, **kw):
    with open(STATE / f"{sid}.cp.log", "a") as f:
        f.write(json.dumps({"t": round(time.time(), 1), **kw}) + "\n")


def main():
    if os.environ.get("CHECKPOINT_OFF"):
        return
    try:
        d = json.load(sys.stdin)
    except Exception:
        return
    if d.get("agent_id"):                             # a subagent's call: the main conversation only
        return
    tpath = d.get("transcript_path") or ""
    sid = str(d.get("session_id", "nosession"))
    STATE.mkdir(parents=True, exist_ok=True)
    sf = STATE / f"{sid}.cp.json"
    st = json.loads(sf.read_text()) if sf.exists() else {"last_cp": 0, "delivered": []}
    out = None
    if tpath:
        try:
            count_calls(tpath, st)
        except Exception as e:
            log(sid, event="count_error", error=str(e)[:200])
    for f in sorted(STATE.glob(f"{sid}.cp*.json")):  # a finished checkpoint not yet delivered: hand over its first note
        if not f.stem.split("cp")[-1].isdigit():
            continue
        cp = int(f.stem.split("cp")[-1])
        if cp in st["delivered"]:
            continue
        r = json.loads(f.read_text()); st["delivered"].append(cp)
        notes = (r.get("structured_output") or {}).get("notes", [])
        if notes:
            out = MSG.format(cp=cp, note=notes[0]["note"])
            log(sid, event="deliver", cp=cp, kind=notes[0]["kind"], note=notes[0]["note"], n_notes=len(notes),
                at_call=st.get("calls"), reader_s=r.get("_wall_s"))
        else:
            log(sid, event="silent", cp=cp, error=r.get("error") if r.get("is_error") else None, reader_s=r.get("_wall_s"))
        break
    if tpath:
        n = st.get("calls", 0)
        if n >= st["last_cp"] + CADENCE:
            subprocess.Popen([sys.executable, str(HOOKS / "checkpoint_reader.py"), sid, tpath, str(n), str(st["last_cp"])],
                             stdout=open(STATE / f"{sid}.reader.log", "a"), stderr=subprocess.STDOUT, start_new_session=True)
            log(sid, event="launch", cp=n, prev=st["last_cp"]); st["last_cp"] = n
    sf.write_text(json.dumps(st))
    if out:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": out}}))


if __name__ == "__main__":
    main()
