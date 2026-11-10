#!/usr/bin/env python3
"""Checks the checkpoint hook without calling any model (the reader runs in CHECKPOINT_DRY mode).

 1. CHECKPOINT_OFF switches it off, and a switched-off call writes no state.
 2. A subagent's call is ignored (main conversation only).
 3. It counts main-conversation tool calls and launches a reader at the 10th, logging the launch.
 4. The reader's packet starts with THIS session's first message and carries the latest steps in full.
 5. A finished checkpoint's first note is delivered once, as additionalContext, and never twice.
 6. Checking goes on: the next reader launches 10 calls later, counted incrementally as the log grows.
 7. CHECKPOINT_CADENCE changes the spacing.
 8. The person's later messages reach the reader, marked [user message]; harness notifications and injected
    context do not.
 9. The next packet marks each earlier note DELIVERED or NOT DELIVERED (only a checkpoint's first note is delivered).
10. Hooks fired in parallel at a checkpoint launch one reader, not several.
11. A session first seen late is not handed its whole backlog in full: the full window is the last two cadences.
12. A session with no transcript is declined after a few calls with one log line, and picked up if one appears.
13. A damaged state file does not stop the hook; results are handed over in numeric order (#999 before #1000).
14. A transcript with undecodable bytes still gives a packet.
15. Old sessions' state goes to CHECKPOINT_PRUNE_CMD, whole; a live session's state is left alone.
16. No per-session reader log and no temporary files are left behind.

Run: python3 test_checkpoint.py   (state goes to a temporary folder, never to your real one)
"""
import json, os, subprocess, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ok = fail = 0


def check(name, cond, detail=""):
    global ok, fail
    print(("  ok   " if cond else "  FAIL ") + name + (f"   {detail}" if detail and not cond else ""))
    ok, fail = ok + bool(cond), fail + (not cond)


def step(i):
    return (json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": f"python3 step_{i}.py"}}]}}) + "\n"
        + json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"rows written: {i}"}]}}) + "\n")


def transcript(path, n_calls, user="Find out why the nightly export drops rows."):
    with open(path, "w") as f:
        f.write(json.dumps({"type": "user", "message": {"content": user}}) + "\n")
        for i in range(n_calls):
            f.write(step(i))


def append_calls(path, start, n):
    """Append n more steps to the transcript, as a live session does (the hook counts incrementally)."""
    with open(path, "a") as f:
        for i in range(start, start + n):
            f.write(step(i))


def append_entry(path, entry):
    with open(path, "a") as f:
        f.write(json.dumps(entry) + "\n")


def wait_for(path, seconds=10):
    for _ in range(int(seconds / 0.25)):
        if path.exists():
            return True
        time.sleep(0.25)
    return False


with tempfile.TemporaryDirectory() as td:
    td = Path(td); state = td / "state"; t = td / "session.jsonl"; transcript(t, 10)
    base_env = {"CHECKPOINT_STATE": str(state)}

    def run(payload, env=None):
        p = subprocess.run([sys.executable, str(HERE / "checkpoint.py")], input=json.dumps(payload),
                           capture_output=True, text=True, env={**os.environ, **base_env, **(env or {})})
        return p.stdout.strip()

    def log(sid="TESTSESS"):
        f = state / f"{sid}.cp.log"
        return f.read_text() if f.exists() else ""

    def packet_after(payload, env):
        pk = Path(env["CHECKPOINT_DRY"])
        if pk.exists():
            pk.rename(pk.with_suffix(f".{time.time_ns()}.old"))
        run(payload, env=env)
        wait_for(pk)
        return pk.read_text() if pk.exists() else ""

    base = dict(session_id="TESTSESS", transcript_path=str(t), cwd=str(td), tool_name="Bash", tool_input={"command": "ls"})

    out = run(base, env={"CHECKPOINT_OFF": "1"})
    check("silent when CHECKPOINT_OFF is set", out == "", out[:120])
    check("...and it wrote no state", not state.exists() or not list(state.glob("TESTSESS*")))

    out = run({**base, "agent_id": "sub-1"})
    check("a subagent's call is ignored: no output, no state, no launch",
          out == "" and not (state / "TESTSESS.cp.json").exists() and "launch" not in log(), out[:120])

    env = {"CHECKPOINT_DRY": str(td / "packet.txt")}
    out = run(base, env=env)
    check("no note to deliver yet, so no output", out == "")
    wait_for(td / "packet.txt")
    packet = (td / "packet.txt").read_text() if (td / "packet.txt").exists() else ""
    check("a reader is launched at the 10th main-conversation call", '"event": "launch", "cp": 10' in log(), log()[:200])
    check("the packet's task is this session's first message",
          "Find out why the nightly export drops rows." in packet.split("# EARLIER STEPS")[0], packet[:200])
    check("the latest steps are in the packet in full", "python3 step_9.py" in packet and "rows written: 9" in packet)

    (state / "TESTSESS.cp010.json").write_text(json.dumps({"structured_output": {"notes": [
        {"kind": "lead", "calls": [7], "note": "What makes #7 write fewer rows than #6?"},
        {"kind": "method", "calls": [3], "note": "Why did #3 return no rows?"}]}, "_wall_s": 9.1}))
    out = run(base, env=env)
    check("the first note is delivered as additionalContext",
          "What makes #7 write fewer rows than #6?" in out and "additionalContext" in out, out[:160])
    out2 = run(base, env=env)
    check("the same note is never delivered twice", "What makes #7" not in out2)

    # the person speaks between steps; the harness injects a notification and a skill body
    append_entry(t, {"type": "user", "message": {"content": "Use the March export, not February."}, "origin": {"kind": "human"}})
    append_entry(t, {"type": "user", "message": {"content": "<task-notification>job 4 finished</task-notification>"},
                     "origin": {"kind": "task-notification"}})
    append_entry(t, {"type": "user", "isMeta": True, "message": {"content": [{"type": "text", "text": "SKILL BODY TEXT"}]}})
    append_calls(t, 10, 9)                                    # 19 calls: not yet due
    run(base, env=env)
    check("no launch before 10 more calls (19 so far)", log().count('"event": "launch"') == 1, log()[-300:])
    append_calls(t, 19, 1)                                    # 20 calls
    packet = packet_after(base, env)
    check("checking goes on: the next reader launches at call 20, counted incrementally",
          '"event": "launch", "cp": 20' in log(), log()[-300:])
    st = json.loads((state / "TESTSESS.cp.json").read_text())
    check("the count is incremental (offset at the end of the file, 20 calls)",
          st["calls"] == 20 and st["offset"] == t.stat().st_size, str({k: st[k] for k in ("calls", "offset")}))
    window = packet.split("IN FULL")[-1]
    check("the person's later message is in the packet, marked [user message]",
          "[user message]\nUse the March export, not February." in window, window[:400])
    check("...while notifications and injected context are not",
          "job 4 finished" not in packet and "SKILL BODY TEXT" not in packet)
    notes = packet.split("# YOUR NOTES AT EARLIER CHECKPOINTS")[-1]
    check("the earlier first note is marked DELIVERED",
          "#10 [lead] DELIVERED: What makes #7" in notes, notes[:300])
    check("...and the second note NOT DELIVERED", "#10 [method] NOT DELIVERED: Why did #3" in notes, notes[:300])

    append_calls(t, 20, 5)                                    # 25 calls
    run(base, env={**env, "CHECKPOINT_CADENCE": "5"})
    check("CHECKPOINT_CADENCE=5 launches at call 25", '"event": "launch", "cp": 25' in log(), log()[-300:])

    # parallel tool calls: eight hooks at once at a checkpoint boundary
    append_calls(t, 25, 10)                                   # 35 calls
    before = log().count('"event": "launch"')
    procs = [subprocess.Popen([sys.executable, str(HERE / "checkpoint.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, env={**os.environ, **base_env, **env}) for _ in range(8)]
    for p in procs:                                           # every hook is started and waiting on its input...
        p.stdin.write(json.dumps(base))
    time.sleep(0.5)
    for p in procs:                                           # ...then all are released together
        p.stdin.close()
    for p in procs:
        p.wait()
    check("eight hooks fired at once launch exactly one reader",
          log().count('"event": "launch"') - before == 1, f"{log().count(chr(34) + 'event' + chr(34) + ': ' + chr(34) + 'launch') - before} launches")

    # a session first seen at call 120 (resumed, or its state lost)
    t2 = td / "late.jsonl"; transcript(t2, 120)
    late = {**base, "session_id": "LATESESS", "transcript_path": str(t2)}
    packet = packet_after(late, {"CHECKPOINT_DRY": str(td / "late_packet.txt")})   # its own file: a reader may still be writing packet.txt
    check("a session first seen at call 120 gets calls 101-120 in full, not 1-120",
          '"cp": 120, "prev": 100' in log("LATESESS") and "(calls #101-#120)" in packet, log("LATESESS")[-200:])
    check("...and calls 1-100 as one line each", "#1 Bash: python3 step_0.py" in packet.split("IN FULL")[0])

    # no transcript: a headless run with session persistence switched off
    t3 = td / "never.jsonl"
    ghost = {**base, "session_id": "GHOSTSESS", "transcript_path": str(t3)}
    for _ in range(6):
        run(ghost, env=env)
    gl = log("GHOSTSESS")
    check("a session with no transcript is declined with one log line after three calls",
          gl.count('"event": "no_transcript"') == 1 and gl.count("\n") == 1 and "count_error" not in gl, gl[:300])
    transcript(t3, 10)
    run(ghost, env=env)
    check("...and is picked up if its transcript appears", '"event": "launch", "cp": 10' in log("GHOSTSESS"), log("GHOSTSESS"))

    # a damaged state file, and results whose numbers cross 999
    t4 = td / "long.jsonl"; transcript(t4, 1005)
    (state / "BIGSESS.cp.json").write_text('{"last_cp": 10')                     # cut off mid-write
    run({**base, "session_id": "BIGSESS", "transcript_path": str(t4)}, env=env)
    st = json.loads((state / "BIGSESS.cp.json").read_text())
    check("a damaged state file is replaced, not fatal", st.get("calls") == 1005, str(st)[:200])
    st.update(launched=[999, 1000], delivered=[], last_cp=1005)
    (state / "BIGSESS.cp.json").write_text(json.dumps(st))
    for c in (999, 1000):
        (state / f"BIGSESS.cp{c:03d}.json").write_text(json.dumps({"structured_output": {"notes": [
            {"kind": "lead", "calls": [c], "note": f"note from #{c}"}]}}))
    out = run({**base, "session_id": "BIGSESS", "transcript_path": str(t4)}, env=env)
    check("checkpoint #999 is handed over before #1000", "note from #999" in out, out[:200])

    # undecodable bytes in the transcript
    t5 = td / "bytes.jsonl"; transcript(t5, 10)
    with open(t5, "ab") as f:
        f.write(b'{"type": "user", "message": {"content": "caf\xe9 \xff\xfe"}}\n')
    pk = td / "bytes_packet.txt"
    p = subprocess.run([sys.executable, str(HERE / "checkpoint_reader.py"), "BYTESESS", str(t5), "10", "0"],
                       capture_output=True, text=True, env={**os.environ, **base_env, "CHECKPOINT_DRY": str(pk)})
    check("a transcript with undecodable bytes still gives a packet", pk.exists() and p.returncode == 0, p.stderr[-300:])

    # pruning: an idle session goes whole to the prune command; a live one stays
    mover = td / "mover.py"; moved = td / "moved.txt"
    mover.write_text(f"import sys\nopen({str(moved)!r}, 'a').write('\\n'.join(sys.argv[1:]) + '\\n')\n")
    old = time.time() - 40 * 86400
    for name in ("OLDSESS.cp.json", "OLDSESS.cp.log", "OLDSESS.cp010.json", "OLDSESS.cp.lock"):
        (state / name).write_text("{}")
        os.utime(state / name, (old, old))
    os.utime(state / "OLDSESS.cp.lock", (time.time() - 31 * 86400,) * 2)
    # a dry run returns before pruning, so call prune directly, as main() does after writing a result
    p = subprocess.run([sys.executable, "-c", "import checkpoint_reader as r; r.prune()"], cwd=HERE, capture_output=True,
                       text=True, env={**os.environ, **base_env, "CHECKPOINT_PRUNE_CMD": f"{sys.executable} {mover}"})
    got = moved.read_text().split() if moved.exists() else []
    check("an idle session's four files go to the prune command together",
          sorted(Path(g).name for g in got) == ["OLDSESS.cp.json", "OLDSESS.cp.lock", "OLDSESS.cp.log", "OLDSESS.cp010.json"],
          f"{got} {p.stderr[-200:]}")
    check("...and no live session's file does", not any("TESTSESS" in g for g in got))
    p = subprocess.run([sys.executable, "-c", "import checkpoint_reader as r; r.prune()"], cwd=HERE, capture_output=True,
                       text=True, env={**os.environ, **base_env, "CHECKPOINT_PRUNE_CMD": f"{sys.executable} {mover}"})
    check("pruning runs at most once a day", len(moved.read_text().split()) == 4)

    check("no per-session reader log is created", not list(state.glob("*.reader.log")))
    check("no temporary files are left behind", not list(state.glob(".*.tmp")), str(list(state.glob(".*"))))

print(f"\n{ok} ok, {fail} failed")
sys.exit(1 if fail else 0)
