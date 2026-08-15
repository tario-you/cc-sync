#!/bin/bash
# Remove cc-sync from this Mac. Leaves your chats exactly as they are:
# the canonical dir, symlinks, pointer files, and transcripts are untouched
# (removing the symlinks would re-silo your accounts).
set -euo pipefail

LABEL="com.cc-sync.session-registry"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist" \
      "$HOME/.local/bin/cc-sync-now" \
      "$HOME/.local/bin/verify-cc-session-sync"
rm -rf "$HOME/.local/share/cc-sync"
echo "cc-sync removed. State kept at ~/.local/state/cc-sync and config at"
echo "~/.config/cc-sync in case you reinstall; delete them if you want a"
echo "clean slate."
