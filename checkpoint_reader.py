#!/usr/bin/env python3
"""The background reader that checkpoint.py launches. Not a hook itself.

  checkpoint_reader.py SESSION_ID TRANSCRIPT_PATH CHECKPOINT_CALL PREV_CHECKPOINT_CALL

Builds a packet from the session's transcript: the task (the person's first message); the lines the session declared
with "Given:" or "Find:" (in its own text, the person's messages, or a .md file the first message names), repeated at
every checkpoint so the reader can hold the session to the question it was asked; one line per earlier step and
per later message from the person; the steps since the last checkpoint in full; and the notes from earlier
checkpoints, each marked by whether the session actually received it (only the first note of a checkpoint is
delivered). It then asks a model, under the brief, for up to three short questions, and writes the answer
beside the session state. checkpoint.py delivers the first note at the session's next tool call.

Settings, from the environment (defaults marked * come from the chosen reader: checkpoint.py, READERS):
  CHECKPOINT_READER     haiku (default) or sonnet
  CHECKPOINT_MODEL      the reader's model *
  CHECKPOINT_EFFORT     its effort * (most of each run's wait is thinking, so lower answers sooner)
  CHECKPOINT_SETTINGS   JSON handed to claude as --settings for the reader's own run *, e.g.
                        {"switchModelsOnFlag": true}, which lets a check that a model's safeguards flag be answered by
                        the model Claude Code falls back to instead of coming back empty
  CHECKPOINT_BRIEF      path to your own brief (default brief.md beside this file)
  CHECKPOINT_LOOK       comma-separated names of short questions your brief asks the reader to answer, in a "look" object,
                        before it writes any note *. A model at low effort skips a question it is not made to answer. The
                        answers stay in the result file; only notes are delivered. A part of the brief between the lines
                        <!-- look --> and <!-- /look --> is sent only when this is set.
  CHECKPOINT_KINDS      the note kinds your brief defines, comma-separated (default method,unverified,overreach,
                        shortcut,lead)
  CHECKPOINT_STATE      as checkpoint.py
  CHECKPOINT_RUN_CHARS  characters kept of each Bash or script result in the latest steps (default 3000; the first
                        two thirds and the last third of a longer one). Other results keep 3000.
  CHECKPOINT_WIDEN      as checkpoint.py: which earlier notes were handed over follows its pick()
  CHECKPOINT_KEEP_DAYS  a session's state is cleared once its newest file is this many days old (default 30; 0 keeps
                        everything). Checked at most once a day.
  CHECKPOINT_PRUNE_CMD  a command that is given the old files as arguments and moves them away (a trash or
                        quarantine tool); unset, they are deleted
"""
import json, os, re, shlex, subprocess, sys, time
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
STATE = Path(os.environ.get("CHECKPOINT_STATE") or HOOKS / "state")
sys.path.insert(0, str(HOOKS))
from checkpoint import pick, setting          # noqa: E402  (one definition of which notes are handed over, and of each reader)
MODEL, EFFORT, SETTINGS = setting("CHECKPOINT_MODEL"), setting("CHECKPOINT_EFFORT"), setting("CHECKPOINT_SETTINGS")
LOOK = [k.strip() for k in setting("CHECKPOINT_LOOK").split(",") if k.strip()]
BRIEF = Path(os.environ.get("CHECKPOINT_BRIEF") or HOOKS / "brief.md").read_text()
BRIEF = (re.sub(r"<!-- /?look -->\n", "", BRIEF) if LOOK else re.sub(r"<!-- look -->\n.*?<!-- /look -->\n", "", BRIEF, flags=re.S))
KINDS = [k.strip() for k in (os.environ.get("CHECKPOINT_KINDS") or "method,unverified,overreach,shortcut,lead").split(",")
         if k.strip()]
KEEP_DAYS = float(os.environ.get("CHECKPOINT_KEEP_DAYS") or 30)
CWD = Path.home() / ".cache" / "claude_checkpoint_cwd"      # an empty folder, so the reader loads no project's files
TASK_CHARS = 6000
RUN_CHARS = int(os.environ.get("CHECKPOINT_RUN_CHARS") or 3000)
SCHEMA = json.dumps({"type": "object", "required": (["look"] if LOOK else []) + ["notes"], "properties": {**({"look": {
    "type": "object", "required": LOOK, "properties": {k: {"type": "string"} for k in LOOK}}} if LOOK else {}), "notes": {"type": "array", "maxItems": 3, "items": {
    "type": "object", "required": ["kind", "calls", "note"], "properties": {
        "kind": {"type": "string", "enum": KINDS},
        "calls": {"type": "array", "items": {"type": "integer"}},
        "note": {"type": "string"}}}}}})
NOT_TYPED = ("<task-notification>", "<local-command-")   # user-role entries the harness writes, not the person
# Code Mode (2026-11-25): a REPL call is one script Claude wrote. The tool calls that script made are written to the
# transcript afterwards as their own calls (isVirtual entries, ids "repl_…"), with nothing saying they ran inside it,
# and a script's result opens with ~400 characters of delivery boilerplate that hid its output from the one-line view.
SCRIPT_TOOL = "REPL"
BOILER = re.compile(r"<system>authentic event nonces[^<]*</system>\s*|<tools-used-before-summary>[^<]*</tools-used-before-summary>\s*")
CODE_MODE_NOTE = ("# HOW TO READ THIS SESSION: IT RUNS IN CODE MODE\nEach REPL call is one JavaScript script the session "
                  "wrote; its output is the script's result, including any calls refused while it ran. Calls marked "
                  "\"inside a script\" are the tool calls a script made, recorded after it: they did not run on their "
                  "own, and their results are also part of that script's output. Claude Code does not record what most "
                  "calls inside a script returned (shown here as \"result not recorded\"): that is a gap in the record, "
                  "not an empty output: judge what such a call returned from the script's output, and ask only when that "
                  "output does not show it. A call refused inside a script "
                  "appears twice, once in the script's output and once as its own line: that is one attempt, not a "
                  "re-run. Hook notes reach the session outside this record, so a note the session quotes may be "
                  "real even though no line below shows it.\n\n")
NOT_RECORDED = "(result not recorded: a call inside a script; what it returned is only in the script's output)"


def result_text(b):
    """A tool result as text. A block that is not text (an image a Read returned, a document) becomes a marker naming
    its type, so the reader sees that something came back instead of an empty result (until 2026-12-05 an opened
    figure reached the reader as nothing, and it asked sessions about figures they had looked at)."""
    c = b.get("content")
    if not isinstance(c, str):
        c = " ".join((i.get("text", "") if i.get("type", "text") == "text" else f"[{i.get('type', 'block')} returned]")
                     for i in (c or []) if isinstance(i, dict))
    return BOILER.sub("", c)


DECLARED = re.compile(r"^[\s>*`\-]*(Given|Find)\s*:\s*(.+?)\s*$", re.M)
MD_PATH = re.compile(r"(?<![\w/.])((?:~/|/)?(?:[\w.\-]+/)+[\w.\-]+\.md)\b")
DECLARED_MAX = 12


def declared_lines(texts, task, cwd):
    """The "Given:" and "Find:" lines the session wrote or was handed: in its own text, the person's messages, the
    task, and any .md file the task names (resolved against the session's working folder; files over 300 kB skipped).
    Distinct lines, latest last, at most DECLARED_MAX, each cut to 300 characters."""
    sources = [task]
    for m in MD_PATH.finditer(task):
        f = Path(os.path.expanduser(m.group(1)))
        f = f if f.is_absolute() else Path(cwd or ".") / f
        try:
            if f.is_file() and f.stat().st_size < 300_000:
                sources.append(f.read_text(errors="replace"))
        except OSError:
            pass
    sources += texts
    seen, out = set(), []
    for s in sources:
        for m in DECLARED.finditer(s or ""):
            line = f"{m.group(1)}: {' '.join(m.group(2).split())}"[:300]
            if line not in seen:
                seen.add(line); out.append(line)
    return out[-DECLARED_MAX:]


EVENT = re.compile(r'<event [^>]*kind="repl-eval"[^>]*\beval="(\d+)"[^>]*>(.*?)</event>', re.S)
DISPATCHED = re.compile(r"\(dispatched #(\d+)\)")   # a script sent to the background; its output comes in a later event


def inside(s):
    return len(s) > 5 and s[5]


def strings(o):
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for v in o.values():
            yield from strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from strings(v)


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
    calls, order, task, events, cwd = {}, [], "", {}, ""
    for raw in open(path, errors="replace"):
        try:
            e = json.loads(raw)
        except Exception:
            continue
        if not isinstance(e, dict):
            continue
        if not cwd and isinstance(e.get("cwd"), str):
            cwd = e["cwd"]
        if 'kind=\\"repl-eval\\"' in raw and e.get("type") != "api-request-blob":
            for st in strings(e):
                for m in EVENT.finditer(st):
                    events[m.group(1)] = m.group(2).strip()   # the last delivery of a script's result wins
        content = (e.get("message") or {}).get("content")
        if e.get("type") == "assistant" and not e.get("isSidechain"):
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text", "").strip():
                    order.append(["text", b["text"].strip()])
                elif b.get("type") == "tool_use":
                    rec = ["call", len(calls) + 1, b.get("name", "?"), b.get("input") or {}, "",
                           e.get("isVirtual") is True or str(b.get("id", "")).startswith("repl_")]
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
    for rec in calls.values():   # a background script's output, delivered later, goes back beside its script
        m = rec[2] == SCRIPT_TOOL and DISPATCHED.search(rec[4])
        if m and m.group(1) in events:
            rec[4] = f"{rec[4]}\n[delivered later] {events[m.group(1)]}"
    return order, (task or "(the person's first message is not in the transcript)"), cwd


def one_line(s):
    if s[0] == "text":
        return "  [session text] " + " ".join(s[1].split())[:300]
    if s[0] == "user":
        return "  [user message] " + " ".join(s[1].split())[:300]
    _, n, tool, inp, res = s[:5]
    if tool == "Bash":
        x = inp.get("command", "")
    elif tool in ("Write", "Edit", "MultiEdit", "Read"):
        x = f"{tool.upper()} {inp.get('file_path', '')}"
    elif tool == SCRIPT_TOOL:
        x = "SCRIPT " + str(inp.get("code", ""))
    else:
        x = json.dumps(inp)[:200]
    where = " (inside a script)" if inside(s) else ""
    if inside(s) and not res.strip():
        res = NOT_RECORDED
    return f"#{n} {tool}{where}: {' '.join(str(x).split())[:180]}  =>  {' '.join(res.split())[:140]}"


def full(s):
    if s[0] == "text":
        return "[session text]\n" + s[1]
    if s[0] == "user":
        t = s[1]
        return "[user message]\n" + (t if len(t) <= TASK_CHARS else t[:TASK_CHARS] + f"\n…[{len(t) - TASK_CHARS:,} characters cut]")
    _, n, tool, inp, res = s[:5]
    if inside(s):
        tool += " (inside a script)"
        if not res.strip():
            res = NOT_RECORDED
    if tool.startswith("Bash"):
        x = inp.get("command", "")
    elif tool == SCRIPT_TOOL:
        x = "SCRIPT\n" + str(inp.get("code", ""))
    elif tool.startswith("Write"):
        x = f"WRITE {inp.get('file_path', '')}\n{inp.get('content', '')}"
    elif tool.startswith("Edit"):
        x = f"EDIT {inp.get('file_path', '')}\n- {inp.get('old_string', '')}\n+ {inp.get('new_string', '')}"
    else:
        x = json.dumps(inp, indent=1)
    x = str(x)
    if len(x) > 6000:
        x = x[:4500] + f"\n…[{len(x) - 6000:,} characters cut]…\n" + x[-1500:]
    cap = RUN_CHARS if tool.startswith(("Bash", SCRIPT_TOOL)) else 3000
    r = res if len(res) <= cap else res[:cap * 2 // 3] + f"\n…[{len(res) - cap:,} characters cut]…\n" + res[-(cap // 3):]
    return f"#{n} {tool}:\n{x}\n=> output of #{n}:\n{r}"


def earlier_notes(sid, cp):
    """Every note written at an earlier checkpoint, marked by whether the session received it. The hook hands over
    only the first note of each checkpoint, and records the checkpoints it has handled in the session state."""
    try:
        st = json.loads((STATE / f"{sid}.cp.json").read_text())
        handled, sent = set(st.get("delivered", [])), st.get("sent", {})
    except (OSError, ValueError):
        handled, sent = set(), {}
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
        went = sent.get(str(c), [0] if c in handled else pick(notes))   # older state recorded no "sent": first note only
        for i, n in enumerate(notes):
            status = ("DELIVERED" if c in handled else "WAITING TO BE DELIVERED") if i in went else "NOT DELIVERED"
            lines.append(f"- checkpoint #{c} [{n.get('kind')}] {status}: {n.get('note')}")
    return "\n".join(lines) or "(none yet)"


def build_packet(sid, tpath, cp, prev):
    order, task, cwd = steps_and_task(tpath)
    upto = [i for i, s in enumerate(order) if s[0] == "call" and s[1] <= cp]
    if not upto:
        raise ValueError(f"no call numbered #{cp} or lower in the transcript")
    idx_last = upto[-1]
    idx_prev = max((i for i, s in enumerate(order) if s[0] == "call" and s[1] <= prev), default=-1)
    earlier = [one_line(s) for s in order[: idx_prev + 1]]
    window = [full(s) for s in order[idx_prev + 1: idx_last + 1]]
    code_mode = any(s[0] == "call" and s[2] == SCRIPT_TOOL for s in order[: idx_last + 1])
    said = [s[1] for s in order[: idx_last + 1] if s[0] in ("text", "user")]
    dec = declared_lines(said, task, cwd)
    return (f"# THE TASK THE SESSION WAS GIVEN (the person's first message)\n{task}\n\n"
            + ("# WHAT THE SESSION DECLARED (its Given: and Find: lines so far)\n" + "\n".join(dec) + "\n\n" if dec else "")
            + (CODE_MODE_NOTE if code_mode else "") +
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
               "--output-format", "json", "--system-prompt", BRIEF, "--json-schema", SCHEMA] + (["--settings", SETTINGS] if SETTINGS else [])
        d = {"is_error": True, "error": "not run"}
        for _ in range(2):
            try:
                p = subprocess.run(cmd, input=packet, capture_output=True, text=True, timeout=600, cwd=CWD,
                                   env={**os.environ, "CHECKPOINT_OFF": "1", "DISABLE_PROMPT_CACHING": "1"})   # one-shot prompt: a cache write only doubles its price
                d = json.loads(p.stdout)
                if not d.get("is_error") and d.get("structured_output") is not None:
                    break
                if d.get("stop_reason") == "refusal":     # the same packet is refused again, and each refusal is billed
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
