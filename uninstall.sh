#!/bin/bash
# Removes the command link, launcher app and runtime copy. Keeps your saved accounts and backups
# (in ~/.claude-rotator) unless you pass --purge, which asks you to type "delete" first.
set -uo pipefail
HOME_DIR="${CLAUDE_ROTATOR_HOME:-$HOME/.claude-rotator}"

if [ "${1:-}" = "--purge" ]; then
  case "$HOME_DIR" in ""|"/"|"$HOME"|"$HOME/") echo "Refusing to delete '$HOME_DIR'."; exit 1;; esac
  echo "This permanently deletes every saved login and backup in:"
  du -sh "$HOME_DIR" 2>/dev/null
  ls "$HOME_DIR/app-profiles" 2>/dev/null | sed 's/^/  account: /'
  [ -t 0 ] || { echo "Not a terminal: nothing deleted."; exit 1; }
  printf 'Type "delete" to continue: '
  read -r answer
  [ "$answer" = "delete" ] || { echo "Nothing deleted."; exit 1; }
fi

LEGACY="$HOME/Library/LaunchAgents/com.claude-rotator.auto.plist"
if [ -f "$LEGACY" ]; then
  /bin/launchctl bootout "gui/$(id -u)/com.claude-rotator.auto" >/dev/null 2>&1
  rm -f "$LEGACY"
fi
LINK="$HOME/.local/bin/claude-rotator"
[ "$(readlink "$LINK" 2>/dev/null)" = "$HOME_DIR/app/bin/claude-rotator" ] && rm -f "$LINK"
rm -rf "$HOME/Applications/claude-rotator.app" "$HOME/Applications/Claude Account Picker.app" "$HOME_DIR/app"

if [ "${1:-}" = "--purge" ]; then
  rm -rf "$HOME_DIR"
  echo "Purged saved accounts and backups."
else
  echo "Uninstalled. Saved accounts and backups kept in $HOME_DIR (use --purge to delete them too)."
fi
