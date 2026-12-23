#!/bin/bash
# Install (or remove) claude-checkpoint-reader as a PostToolUse hook.
#
#   bash install.sh                    for every project: ~/.claude/settings.json (or $CLAUDE_CONFIG_DIR's)
#   bash install.sh --project DIR      for one project: DIR/.claude/settings.json
#   bash install.sh --reader sonnet    which reader: haiku (Haiku 5.5 high, the default) or sonnet (Sonnet 5.6 low);
#                                      run it again with the other name to switch. Without it an existing choice is kept
#   bash install.sh --uninstall [--project DIR]
#
# The scripts are copied to ~/.claude/checkpoint-reader/ (state goes in its state/ folder). Settings files are
# edited with python3; the previous file is kept as settings.json.ckpt-bak. Restart open sessions afterwards.
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
CONFIG="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
DEST="$CONFIG/checkpoint-reader"
SETTINGS="$CONFIG/settings.json"
ACTION=add
READER=""
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) ACTION=remove ;;
    --project) SETTINGS="$2/.claude/settings.json"; shift ;;
    --reader) READER="${2:-}"; shift
      case "$READER" in haiku|sonnet) ;; *) echo "--reader takes haiku or sonnet" >&2; exit 2 ;; esac ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
command -v claude >/dev/null || echo "warning: claude is not on PATH; the reader runs 'claude -p'" >&2

if [ "$ACTION" = add ]; then
  mkdir -p "$DEST"
  cp "$HERE/checkpoint.py" "$HERE/checkpoint_reader.py" "$HERE/brief.md" "$DEST/"
fi

python3 - "$ACTION" "$SETTINGS" "python3 $DEST/checkpoint.py" "$READER" <<'PY'
import json, os, re, shutil, sys
action, path, command, reader = sys.argv[1:5]
path = os.path.realpath(os.path.expanduser(path))
if action == "remove" and not os.path.exists(path):
    sys.exit(0)
os.makedirs(os.path.dirname(path), exist_ok=True)
s = json.load(open(path)) if os.path.exists(path) else {}
hooks = s.setdefault("hooks", {})
ours = lambda m: [h["command"] for h in m.get("hooks", []) if "checkpoint-reader/checkpoint.py" in h.get("command", "")]
post = [m for m in hooks.get("PostToolUse", []) if not ours(m)]
if action == "add":
    before = re.search(r"--reader (\w+)", " ".join(c for m in hooks.get("PostToolUse", []) for c in ours(m)))
    reader = reader or (before.group(1) if before else "haiku")
    command += f" --reader {reader}"
    print(f"reader: {reader}" + ("" if before or reader != "haiku" else "  (--reader sonnet for the stronger, dearer one)"))
    post.append({"matcher": "*", "hooks": [{"type": "command", "command": command}]})
if post:
    hooks["PostToolUse"] = post
else:
    hooks.pop("PostToolUse", None)
if not hooks:
    s.pop("hooks")
if os.path.exists(path):
    shutil.copy2(path, path + ".ckpt-bak")
with open(path + ".ckpt-tmp", "w") as fh:
    fh.write(json.dumps(s, indent=2, ensure_ascii=False) + "\n")
os.replace(path + ".ckpt-tmp", path)
print(f"{'added to' if action == 'add' else 'removed from'} {path}")
PY

if [ "$ACTION" = remove ]; then
  rm -f "$DEST/checkpoint.py" "$DEST/checkpoint_reader.py" "$DEST/brief.md"
  echo "removed the scripts; state kept in $DEST/state (delete it if you like)"
else
  echo "installed in $DEST; restart open Claude Code sessions"
fi
