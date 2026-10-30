#!/usr/bin/env python3
"""The background reader that checkpoint.py launches. Not a hook itself.

  checkpoint_reader.py SESSION_ID TRANSCRIPT_PATH CHECKPOINT_CALL PREV_CHECKPOINT_CALL

Builds a packet from the session's transcript: the task (the session's first message), one line per earlier step,
the steps since the last checkpoint in full, and the notes it sent earlier. It then asks a cheap model, under
brief.md, for up to three short questions, and writes the answer beside the session state. checkpoint.py delivers the
first note at the session's next tool call.

Settings, from the environment: CHECKPOINT_MODEL (default haiku), CHECKPOINT_EFFORT (default high; most of each
run's wait is thinking, so lower effort answers sooner), CHECKPOINT_BRIEF (path to your own brief),
CHECKPOINT_STATE (as checkpoint.py), CHECKPOINT_KEEP_DAYS (state kept, default 30).
"""
import json, os, subprocess, sys, time
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
STATE = Path(os.environ.get("CHECKPOINT_STATE") or HOOKS / "state")
BRIEF = Path(os.environ.get("CHECKPOINT_BRIEF") or HOOKS / "brief.md").read_text()
MODEL = os.environ.get("CHECKPOINT_MODEL") or "haiku"
EFFORT = os.environ.get("CHECKPOINT_EFFORT") or "high"
KEEP_DAYS = float(os.environ.get("CHECKPOINT_KEEP_DAYS") or 30)
CWD = Path.home() / ".cache" / "claude_checkpoint_cwd"      # an empty folder, so the reader loads no project's files
TASK_CHARS = 6000
SCHEMA = json.dumps({"type": "object", "required": ["notes"], "properties": {"notes": {"type": "array", "maxItems": 3, "items": {
    "type": "object", "required": ["kind", "calls", "note"], "properties": {
        "kind": {"type": "string", "enum": ["method", "unverified", "overreach", "shortcut", "lead"]},
        "calls": {"type": "array", "items": {"type": "integer"}},
        "note": {"type": "string"}}}}}})


def result_text(b):
    c = b.get("content")
    if isinstance(c, str):
        return c
    return " ".join(i.get("text", "") for i in (c or []) if isinstance(i, dict))


def steps_and_task(path):
    """The session's steps in order, and its first user message (the task it was given)."""
    calls, order, task = {}, [], ""
    for raw in open(path, errors="replace"):
        try:
            e = json.loads(raw)
        except Exception:
            continue
        if e.get("type") == "user" and not task:
            c = e["message"].get("content")
            t = c if isinstance(c, str) else " ".join(i.get("text", "") for i in (c or []) if isinstance(i, dict) and i.get("type") == "text")
            if t.strip():
                task = t.strip()[:TASK_CHARS]
        if e.get("type") == "assistant" and not e.get("isSidechain"):
            for b in e["message"].get("content", []) or []:
                if b.get("type") == "text" and b.get("text", "").strip():
                    order.append(["text", b["text"].strip()])
                elif b.get("type") == "tool_use":
                    rec = ["call", len(calls) + 1, b["name"], b.get("input") or {}, ""]
                    calls[b["id"]] = rec; order.append(rec)
        elif e.get("type") == "user" and isinstance(e["message"].get("content"), list):
            for b in e["message"]["content"]:
                if b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                    calls[b["tool_use_id"]][4] = result_text(b)
    return order, (task or "(the session's first message is not in the transcript)")


def one_line(s):
    if s[0] == "text":
        return "  [session text] " + " ".join(s[1].split())[:300]
    _, n, tool, inp, res = s
    if tool == "Bash":
        x = inp.get("command", "")
    elif tool in ("Write", "Edit", "MultiEdit", "Read"):
        x = f"{tool.upper()} {inp.get('file_path', '')}"
    else:
        x = json.dumps(inp)[:200]
    return f"#{n} {tool}: {' '.join(x.split())[:180]}  =>  {' '.join(res.split())[:140]}"


def full(s):
    if s[0] == "text":
        return "[session text]\n" + s[1]
    _, n, tool, inp, res = s
    if tool == "Bash":
        x = inp.get("command", "")
    elif tool == "Write":
        x = f"WRITE {inp.get('file_path', '')}\n{inp.get('content', '')}"
    elif tool == "Edit":
        x = f"EDIT {inp.get('file_path', '')}\n- {inp.get('old_string', '')}\n+ {inp.get('new_string', '')}"
    else:
        x = json.dumps(inp, indent=1)
    if len(x) > 6000:
        x = x[:4500] + f"\n…[{len(x) - 6000:,} characters cut]…\n" + x[-1500:]
    r = res if len(res) <= 3000 else res[:2000] + f"\n…[{len(res) - 3000:,} characters cut]…\n" + res[-1000:]
    return f"#{n} {tool}:\n{x}\n=> output of #{n}:\n{r}"


def prune():
    """Drop state older than CHECKPOINT_KEEP_DAYS, so the folder does not grow without end."""
    cutoff = time.time() - KEEP_DAYS * 86400
    for f in STATE.glob("*"):
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def main():
    sid, tpath, cp, prev = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
    if not os.environ.get("CHECKPOINT_DRY"):
        time.sleep(3)                                 # let the checkpoint call's own result reach the transcript
    order, task = steps_and_task(tpath)
    idx_last = max(i for i, s in enumerate(order) if s[0] == "call" and s[1] <= cp)
    idx_prev = max((i for i, s in enumerate(order) if s[0] == "call" and s[1] <= prev), default=-1)
    earlier = [one_line(s) for s in order[: idx_prev + 1]]
    window = [full(s) for s in order[idx_prev + 1: idx_last + 1]]
    sent = []
    for f in sorted(STATE.glob(f"{sid}.cp*.json")):
        tail = f.stem.split("cp")[-1]
        if not tail.isdigit():
            continue
        for n in (json.loads(f.read_text()).get("structured_output") or {}).get("notes", []):
            sent.append((int(tail), n))
    prior = "\n".join(f"- at checkpoint #{c} [{n['kind']}] {n['note']}" for c, n in sent) or "(none yet)"
    packet = (f"# THE TASK THE SESSION WAS GIVEN\n{task}\n\n# EARLIER STEPS, ONE LINE EACH (calls #1-#{prev})\n"
              + ("\n".join(earlier) if earlier else "(none)")
              + f"\n\n# STEPS SINCE YOUR LAST CHECKPOINT (calls #{prev + 1}-#{cp}), IN FULL\n\n" + "\n\n".join(window)
              + "\n\n# NOTES YOU SENT AT EARLIER CHECKPOINTS OF THIS SESSION\n" + prior
              + "\n\nDecide now: which notes, if any, to send at this checkpoint.")
    if os.environ.get("CHECKPOINT_DRY"):              # test hook: write the packet, call nothing
        Path(os.environ["CHECKPOINT_DRY"]).write_text(packet); return
    CWD.mkdir(parents=True, exist_ok=True)
    # --safe-mode: no CLAUDE.md, plugins, hooks or MCP servers in the reader's session; --tools "": it only reads.
    cmd = ["claude", "-p", "--safe-mode", "--model", MODEL, "--effort", EFFORT, "--tools", "", "--no-session-persistence",
           "--output-format", "json", "--system-prompt", BRIEF, "--json-schema", SCHEMA]
    t0 = time.time(); d = {"is_error": True, "error": "not run"}
    for _ in range(2):
        try:
            p = subprocess.run(cmd, input=packet, capture_output=True, text=True, timeout=600, cwd=CWD,
                               env={**os.environ, "CHECKPOINT_OFF": "1"})
            d = json.loads(p.stdout)
            if not d.get("is_error") and d.get("structured_output") is not None:
                break
        except Exception as e:
            d = {"is_error": True, "error": str(e)[:300]}
        time.sleep(5)
    d.update(_cp=cp, _prev=prev, _packet_chars=len(packet), _wall_s=round(time.time() - t0, 1))
    tmp = STATE / f".{sid}.cp{cp:03d}.json.tmp"
    tmp.write_text(json.dumps(d)); tmp.rename(STATE / f"{sid}.cp{cp:03d}.json")
    prune()


if __name__ == "__main__":
    main()
