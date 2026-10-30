#!/bin/bash
# Install (or remove) claude-checkpoint-reader as a PostToolUse hook.
#
#   bash install.sh                    for every project: ~/.claude/settings.json (or $CLAUDE_CONFIG_DIR's)
#   bash install.sh --project DIR      for one project: DIR/.claude/settings.json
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
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) ACTION=remove ;;
    --project) SETTINGS="$2/.claude/settings.json"; shift ;;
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

python3 - "$ACTION" "$SETTINGS" "python3 $DEST/checkpoint.py" <<'PY'
import json, os, shutil, sys
action, path, command = sys.argv[1:4]
path = os.path.realpath(os.path.expanduser(path))
if action == "remove" and not os.path.exists(path):
    sys.exit(0)
os.makedirs(os.path.dirname(path), exist_ok=True)
s = json.load(open(path)) if os.path.exists(path) else {}
hooks = s.setdefault("hooks", {})
post = [m for m in hooks.get("PostToolUse", [])
        if not any("checkpoint-reader/checkpoint.py" in h.get("command", "") for h in m.get("hooks", []))]
if action == "add":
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
