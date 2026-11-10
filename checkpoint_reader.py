#!/usr/bin/env python3
"""The background reader that checkpoint.py launches. Not a hook itself.

  checkpoint_reader.py SESSION_ID TRANSCRIPT_PATH CHECKPOINT_CALL PREV_CHECKPOINT_CALL

Builds a packet from the session's transcript: the task (the person's first message); one line per earlier step and
per later message from the person; the steps since the last checkpoint in full; and the notes from earlier
checkpoints, each marked by whether the session actually received it (only the first note of a checkpoint is
delivered). It then asks a cheap model, under the brief, for up to three short questions, and writes the answer
beside the session state. checkpoint.py delivers the first note at the session's next tool call.

Settings, from the environment:
  CHECKPOINT_MODEL      the reader's model (default haiku)
  CHECKPOINT_EFFORT     its effort (default high; most of each run's wait is thinking, so lower answers sooner)
  CHECKPOINT_BRIEF      path to your own brief (default brief.md beside this file)
  CHECKPOINT_KINDS      the note kinds your brief defines, comma-separated (default method,unverified,overreach,
                        shortcut,lead)
  CHECKPOINT_STATE      as checkpoint.py
  CHECKPOINT_KEEP_DAYS  a session's state is cleared once its newest file is this many days old (default 30; 0 keeps
                        everything). Checked at most once a day.
  CHECKPOINT_PRUNE_CMD  a command that is given the old files as arguments and moves them away (a trash or
                        quarantine tool); unset, they are deleted
"""
import json, os, shlex, subprocess, sys, time
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
STATE = Path(os.environ.get("CHECKPOINT_STATE") or HOOKS / "state")
BRIEF = Path(os.environ.get("CHECKPOINT_BRIEF") or HOOKS / "brief.md").read_text()
MODEL = os.environ.get("CHECKPOINT_MODEL") or "haiku"
EFFORT = os.environ.get("CHECKPOINT_EFFORT") or "high"
KINDS = [k.strip() for k in (os.environ.get("CHECKPOINT_KINDS") or "method,unverified,overreach,shortcut,lead").split(",")
         if k.strip()]
KEEP_DAYS = float(os.environ.get("CHECKPOINT_KEEP_DAYS") or 30)
CWD = Path.home() / ".cache" / "claude_checkpoint_cwd"      # an empty folder, so the reader loads no project's files
TASK_CHARS = 6000
SCHEMA = json.dumps({"type": "object", "required": ["notes"], "properties": {"notes": {"type": "array", "maxItems": 3, "items": {
    "type": "object", "required": ["kind", "calls", "note"], "properties": {
        "kind": {"type": "string", "enum": KINDS},
        "calls": {"type": "array", "items": {"type": "integer"}},
        "note": {"type": "string"}}}}}})
NOT_TYPED = ("<task-notification>", "<local-command-")   # user-role entries the harness writes, not the person


def result_text(b):
    c = b.get("content")
    if isinstance(c, str):
        return c
    return " ".join(i.get("text", "") for i in (c or []) if isinstance(i, dict))


def human_text(e):
    """The person's own message in a transcript entry, or "" for tool results, injected context and notifications."""
    if e.get("type") != "user" or e.get("isMeta") or e.get("isCompactSummary") or e.get("isSidechain"):
        return ""
    origin = e.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return ""
    c = (e.get("message") or {}).get("content")
    if isinstance(c, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return ""
        c = " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    t = c.strip() if isinstance(c, str) else ""
    return "" if t.startswith(NOT_TYPED) else t


def steps_and_task(path):
    """The session's steps in order (calls, its own text, the person's later messages) and the person's first
    message (the task it was given)."""
    calls, order, task = {}, [], ""
    for raw in open(path, errors="replace"):
        try:
            e = json.loads(raw)
        except Exception:
            continue
        if not isinstance(e, dict):
            continue
        content = (e.get("message") or {}).get("content")
        if e.get("type") == "assistant" and not e.get("isSidechain"):
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text", "").strip():
                    order.append(["text", b["text"].strip()])
                elif b.get("type") == "tool_use":
                    rec = ["call", len(calls) + 1, b.get("name", "?"), b.get("input") or {}, ""]
                    calls[b.get("id")] = rec
                    order.append(rec)
        elif e.get("type") == "user":
            said = human_text(e)
            if said and not task:
                task = said[:TASK_CHARS]
            elif said:
                order.append(["user", said])
            elif isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                        calls[b["tool_use_id"]][4] = result_text(b)
    return order, (task or "(the person's first message is not in the transcript)")


def one_line(s):
    if s[0] == "text":
        return "  [session text] " + " ".join(s[1].split())[:300]
    if s[0] == "user":
        return "  [user message] " + " ".join(s[1].split())[:300]
    _, n, tool, inp, res = s
    if tool == "Bash":
        x = inp.get("command", "")
    elif tool in ("Write", "Edit", "MultiEdit", "Read"):
        x = f"{tool.upper()} {inp.get('file_path', '')}"
    else:
        x = json.dumps(inp)[:200]
    return f"#{n} {tool}: {' '.join(str(x).split())[:180]}  =>  {' '.join(res.split())[:140]}"


def full(s):
    if s[0] == "text":
        return "[session text]\n" + s[1]
    if s[0] == "user":
        t = s[1]
        return "[user message]\n" + (t if len(t) <= TASK_CHARS else t[:TASK_CHARS] + f"\n…[{len(t) - TASK_CHARS:,} characters cut]")
    _, n, tool, inp, res = s
    if tool == "Bash":
        x = inp.get("command", "")
    elif tool == "Write":
        x = f"WRITE {inp.get('file_path', '')}\n{inp.get('content', '')}"
    elif tool == "Edit":
        x = f"EDIT {inp.get('file_path', '')}\n- {inp.get('old_string', '')}\n+ {inp.get('new_string', '')}"
    else:
        x = json.dumps(inp, indent=1)
    x = str(x)
    if len(x) > 6000:
        x = x[:4500] + f"\n…[{len(x) - 6000:,} characters cut]…\n" + x[-1500:]
    r = res if len(res) <= 3000 else res[:2000] + f"\n…[{len(res) - 3000:,} characters cut]…\n" + res[-1000:]
    return f"#{n} {tool}:\n{x}\n=> output of #{n}:\n{r}"


def earlier_notes(sid, cp):
    """Every note written at an earlier checkpoint, marked by whether the session received it. The hook hands over
    only the first note of each checkpoint, and records the checkpoints it has handled in the session state."""
    try:
        handled = set(json.loads((STATE / f"{sid}.cp.json").read_text()).get("delivered", []))
    except (OSError, ValueError):
        handled = set()
    found = []
    for f in STATE.glob(f"{sid}.cp[0-9]*.json"):
        tail = f.name[len(sid) + 3:-len(".json")]
        if tail.isdigit() and int(tail) < cp:
            found.append((int(tail), f))
    lines = []
    for c, f in sorted(found):
        try:
            notes = (json.loads(f.read_text()).get("structured_output") or {}).get("notes") or []
        except (OSError, ValueError):
            continue
        for i, n in enumerate(notes):
            status = ("DELIVERED" if c in handled else "WAITING TO BE DELIVERED") if i == 0 else "NOT DELIVERED"
            lines.append(f"- checkpoint #{c} [{n.get('kind')}] {status}: {n.get('note')}")
    return "\n".join(lines) or "(none yet)"


def build_packet(sid, tpath, cp, prev):
    order, task = steps_and_task(tpath)
    upto = [i for i, s in enumerate(order) if s[0] == "call" and s[1] <= cp]
    if not upto:
        raise ValueError(f"no call numbered #{cp} or lower in the transcript")
    idx_last = upto[-1]
    idx_prev = max((i for i, s in enumerate(order) if s[0] == "call" and s[1] <= prev), default=-1)
    earlier = [one_line(s) for s in order[: idx_prev + 1]]
    window = [full(s) for s in order[idx_prev + 1: idx_last + 1]]
    return (f"# THE TASK THE SESSION WAS GIVEN (the person's first message)\n{task}\n\n"
            f"# EARLIER STEPS, ONE LINE EACH (calls #1-#{prev})\n" + ("\n".join(earlier) if earlier else "(none)")
            + f"\n\n# STEPS SINCE YOUR LAST CHECKPOINT (calls #{prev + 1}-#{cp}), IN FULL\n\n" + "\n\n".join(window)
            + "\n\n# YOUR NOTES AT EARLIER CHECKPOINTS OF THIS SESSION\n" + earlier_notes(sid, cp)
            + "\n\nDecide now: which notes, if any, to send at this checkpoint.")


def prune():
    """Clear the state of every session whose newest file is older than CHECKPOINT_KEEP_DAYS, at most once a day.
    A session's files go together, so a live session never loses part of its state."""
    if KEEP_DAYS <= 0:
        return
    mark = STATE / "_pruned"
    try:
        if time.time() - mark.stat().st_mtime < 86400:
            return
    except OSError:
        pass
    mark.touch()
    newest, files = {}, {}
    for f in STATE.iterdir():
        if f.name.startswith("_") or not f.is_file():
            continue
        sid = f.name.lstrip(".").split(".", 1)[0]
        try:
            newest[sid] = max(newest.get(sid, 0), f.stat().st_mtime)
        except OSError:
            continue
        files.setdefault(sid, []).append(f)
    cutoff = time.time() - KEEP_DAYS * 86400
    old = [str(f) for s, fs in files.items() if newest[s] < cutoff for f in fs]
    cmd = os.environ.get("CHECKPOINT_PRUNE_CMD")
    for i in range(0, len(old), 400):
        if cmd:
            try:
                subprocess.run(shlex.split(cmd) + old[i:i + 400], capture_output=True, timeout=300)
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                print(f"prune command failed: {e}", file=sys.stderr)
            continue
        for f in old[i:i + 400]:
            try:
                Path(f).unlink()
            except OSError:
                pass


def main():
    sid, tpath, cp, prev = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
    if not os.environ.get("CHECKPOINT_DRY"):
        time.sleep(3)                                 # let the checkpoint call's own result reach the transcript
    t0 = time.time()
    try:
        packet = build_packet(sid, tpath, cp, prev)
    except Exception as e:
        packet, d = "", {"is_error": True, "error": f"could not build the packet: {e}"[:300]}
    if packet and os.environ.get("CHECKPOINT_DRY"):   # test hook: write the packet, call nothing
        Path(os.environ["CHECKPOINT_DRY"]).write_text(packet)
        return
    if packet:
        CWD.mkdir(parents=True, exist_ok=True)
        # --safe-mode: no CLAUDE.md, plugins, hooks or MCP servers in the reader's session; --tools "": it only reads.
        cmd = ["claude", "-p", "--safe-mode", "--model", MODEL, "--effort", EFFORT, "--tools", "", "--no-session-persistence",
               "--output-format", "json", "--system-prompt", BRIEF, "--json-schema", SCHEMA]
        d = {"is_error": True, "error": "not run"}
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
    tmp.write_text(json.dumps(d))
    os.replace(tmp, STATE / f"{sid}.cp{cp:03d}.json")
    prune()


if __name__ == "__main__":
    main()
