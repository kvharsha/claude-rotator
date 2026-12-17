#!/bin/bash
# Installs claude-rotator for the current user. Safe to re-run. Nothing runs in the background.
#   - copies the code to ~/.claude-rotator/app (so it works when the external drive is unplugged)
#   - links the command into ~/.local/bin
#   - creates ~/Applications/claude-rotator.app, so Cmd+Space -> "claude-rotator" opens the account picker
#   - removes the old background agent and picker app of earlier versions
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="${CLAUDE_ROTATOR_HOME:-$HOME/.claude-rotator}"
APP="$HOME_DIR/app"
# Pick a Python that is light (macOS's own starts in ~15 MB, a Homebrew one needs ~22 MB) and that does not
# live on an external drive: /usr/bin/python3 is a stub that runs whichever Xcode xcode-select has chosen,
# and that can be on a drive that is not always plugged in.
PY=""
for cand in /usr/bin/python3 /Library/Developer/CommandLineTools/usr/bin/python3 "$(command -v python3 || true)"; do
  [ -x "$cand" ] || continue
  exe="$(env -i "$cand" -c 'import sys; print(sys.executable); sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null)" || continue
  case "$exe" in /Volumes/*) continue;; esac
  PY="$cand"
  break
done
[ -n "$PY" ] || { echo "No Python 3.9+ found that is not on an external drive"; exit 1; }
case "$PY" in *[!A-Za-z0-9_./-]*) echo "Unsupported characters in the Python path: $PY"; exit 1;; esac

mkdir -p "$HOME_DIR" "$APP" "$HOME/.local/bin" "$HOME/Applications"
chmod 700 "$HOME_DIR"
rsync -a --delete --exclude '__pycache__' "$SRC/claude_rotator" "$SRC/bin" "$APP/"
sed -i '' "1s|.*|#!$PY|" "$APP/bin/claude-rotator"      # the installed command runs on the chosen Python
chmod +x "$APP/bin/claude-rotator"
ln -sfn "$APP/bin/claude-rotator" "$HOME/.local/bin/claude-rotator"

# earlier versions installed a launchd agent; it is not needed any more
LEGACY="$HOME/Library/LaunchAgents/com.claude-rotator.auto.plist"
if [ -f "$LEGACY" ]; then
  /bin/launchctl bootout "gui/$(id -u)/com.claude-rotator.auto" >/dev/null 2>&1 || true
  rm -f "$LEGACY"
fi
rm -rf "$HOME/Applications/Claude Account Picker.app"

LAUNCHER="$HOME/Applications/claude-rotator.app"
NEW="$HOME/Applications/.claude-rotator-new.app"
rm -rf "$NEW"
ENVPART=""
if [ -n "${CLAUDE_ROTATOR_HOME:-}" ]; then
  case "$CLAUDE_ROTATOR_HOME" in *\"*|*\\*) echo "CLAUDE_ROTATOR_HOME may not contain quotes or backslashes"; exit 1;; esac
  ENVPART="\"CLAUDE_ROTATOR_HOME=\" & quoted form of \"$CLAUDE_ROTATOR_HOME\" & \" \" & "
fi
osacompile -o "$NEW" -e "do shell script ${ENVPART}quoted form of \"$PY\" & \" \" & quoted form of \"$APP/bin/claude-rotator\" & \" pick > /dev/null 2>&1\""
rm -rf "$LAUNCHER"            # only after the new one was built successfully
mv "$NEW" "$LAUNCHER"

echo "Installed."
echo "  picker  : press Cmd+Space, type  claude-rotator   ($LAUNCHER)"
echo "  command : $HOME/.local/bin/claude-rotator"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "  note    : ~/.local/bin is not on your PATH yet";; esac
