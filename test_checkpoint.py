#!/usr/bin/env python3
"""Checks the checkpoint hook without calling any model (the reader runs in CHECKPOINT_DRY mode).

 1. CHECKPOINT_OFF switches it off, and a switched-off call writes no state.
 2. A subagent's call is ignored (main conversation only).
 3. It counts main-conversation tool calls and launches a reader at the 10th, logging the launch.
 4. The reader's packet starts with THIS session's first message and carries the latest steps in full.
 5. A finished checkpoint's first note is delivered once, as additionalContext, and never twice.
 6. Checking goes on: the next reader launches 10 calls later, counted incrementally as the log grows.
 7. CHECKPOINT_CADENCE changes the spacing.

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


def transcript(path, n_calls, user="Find out why the nightly export drops rows."):
    with open(path, "w") as f:
        f.write(json.dumps({"type": "user", "message": {"content": user}}) + "\n")
        for i in range(n_calls):
            f.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": f"python3 step_{i}.py"}}]}}) + "\n")
            f.write(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"rows written: {i}"}]}}) + "\n")


def append_calls(path, start, n):
    """Append n more steps to the transcript, as a live session does (the hook counts incrementally)."""
    with open(path, "a") as f:
        for i in range(start, start + n):
            f.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": f"python3 step_{i}.py"}}]}}) + "\n")
            f.write(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"rows written: {i}"}]}}) + "\n")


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

    def log():
        f = state / "TESTSESS.cp.log"
        return f.read_text() if f.exists() else ""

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
        {"kind": "lead", "calls": [7], "note": "What makes #7 write fewer rows than #6?"}]}, "_wall_s": 9.1}))
    out = run(base, env=env)
    check("the first note is delivered as additionalContext",
          "What makes #7 write fewer rows than #6?" in out and "additionalContext" in out, out[:160])
    out2 = run(base, env=env)
    check("the same note is never delivered twice", "What makes #7" not in out2)

    (td / "packet.txt").unlink()
    append_calls(t, 10, 9)                                    # 19 calls: not yet due
    run(base, env=env)
    check("no launch before 10 more calls (19 so far)", log().count('"event": "launch"') == 1, log()[-300:])
    append_calls(t, 19, 1)                                    # 20 calls
    run(base, env=env)
    check("checking goes on: the next reader launches at call 20, counted incrementally",
          '"event": "launch", "cp": 20' in log(), log()[-300:])
    st = json.loads((state / "TESTSESS.cp.json").read_text())
    check("the count is incremental (offset at the end of the file, 20 calls)",
          st["calls"] == 20 and st["offset"] == t.stat().st_size, str({k: st[k] for k in ("calls", "offset")}))

    append_calls(t, 20, 5)                                    # 25 calls
    run(base, env={**env, "CHECKPOINT_CADENCE": "5"})
    check("CHECKPOINT_CADENCE=5 launches at call 25", '"event": "launch", "cp": 25' in log(), log()[-300:])

print(f"\n{ok} ok, {fail} failed")
sys.exit(1 if fail else 0)
