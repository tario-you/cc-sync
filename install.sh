#!/bin/bash
# cc-sync installer — one command:
#
#   curl -fsSL https://raw.githubusercontent.com/tario-you/cc-sync/main/install.sh | bash
#
# Installs to ~/.local/share/cc-sync, links commands into ~/.local/bin,
# registers a LaunchAgent (WatchPaths + every 5 min), runs the first sync,
# and proves the whole chain with the verifier. Idempotent — rerun any time
# to upgrade. macOS only (the Claude desktop app's session dir lives in
# ~/Library/Application Support).

set -euo pipefail

RAW="${CC_SYNC_RAW:-https://raw.githubusercontent.com/tario-you/cc-sync/main}"
SHARE="$HOME/.local/share/cc-sync"
BIN="$HOME/.local/bin"
CONFIG="$HOME/.config/cc-sync/config.json"
PLIST="$HOME/Library/LaunchAgents/com.cc-sync.session-registry.plist"
LABEL="com.cc-sync.session-registry"
SESSIONS="$HOME/Library/Application Support/Claude/claude-code-sessions"
PROJECTS="$HOME/.claude/projects"

say() { printf '%s\n' "$*"; }
die() { printf 'cc-sync install: %s\n' "$*" >&2; exit 1; }

[ "$(uname)" = "Darwin" ] || die "macOS only"
[ -d "$SESSIONS" ] || die "no Claude desktop session dir at $SESSIONS — install and sign in to the Claude desktop app first"

mkdir -p "$SHARE" "$BIN" "$HOME/.local/state/cc-sync" "$HOME/.config/cc-sync" \
         "$HOME/Library/LaunchAgents" "$PROJECTS"

# --- fetch (or copy, when running from a clone) ---------------------------
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-/dev/null}")" 2>/dev/null && pwd || true)"
fetch() { # $1 = repo path, $2 = dest
  if [ -n "$SRC_DIR" ] && [ -f "$SRC_DIR/$1" ]; then
    cp "$SRC_DIR/$1" "$2"
  else
    curl -fsSL "$RAW/$1" -o "$2"
  fi
}
fetch bin/cc-sync.py "$SHARE/cc-sync.py"
fetch bin/verify-cc-session-sync.py "$SHARE/verify-cc-session-sync.py"
chmod +x "$SHARE/cc-sync.py" "$SHARE/verify-cc-session-sync.py"
ln -sf "$SHARE/cc-sync.py" "$BIN/cc-sync-now"
ln -sf "$SHARE/verify-cc-session-sync.py" "$BIN/verify-cc-session-sync"
say "installed scripts -> $SHARE"

# --- migrate a pre-cc-sync bespoke install, if present --------------------
OLD_LABEL="com.tarioyou.cc-session-registry-sync"
OLD_PLIST="$HOME/Library/LaunchAgents/$OLD_LABEL.plist"
OLD_SYNC="$HOME/.claude/scripts/cc-session-registry-sync.py"
OLD_STATE="$HOME/.claude/scripts/cc-session-registry-state.json"
if [ -f "$OLD_PLIST" ]; then
  launchctl bootout "gui/$(id -u)/$OLD_LABEL" 2>/dev/null || true
  rm -f "$OLD_PLIST"
  say "migrated: retired legacy LaunchAgent $OLD_LABEL"
fi
if [ -f "$OLD_STATE" ] && [ ! -f "$HOME/.local/state/cc-sync/state.json" ]; then
  cp "$OLD_STATE" "$HOME/.local/state/cc-sync/state.json"
  say "migrated: carried over rename/archive pins from $OLD_STATE"
fi
if [ -f "$OLD_SYNC" ] && [ ! -f "$CONFIG" ]; then
  # carry over the canonical dir + excluded accounts the old script hardcoded
  /usr/bin/python3 - "$OLD_SYNC" "$CONFIG" <<'PY'
import re, sys, json
src = open(sys.argv[1]).read()
u = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
acct = re.search(r"CANON_ACCOUNT\s*=\s*'(%s)'" % u, src)
org = re.search(r"CANON_ORG\s*=\s*'(%s)'" % u, src)
exm = re.search(r"EXCLUDE_ACCOUNTS\s*=\s*\{([^}]*)\}", src)
if acct and org:
    cfg = {'canonical_account': acct.group(1), 'canonical_org': org.group(1),
           'exclude_accounts': re.findall(u, exm.group(1)) if exm else []}
    json.dump(cfg, open(sys.argv[2], 'w'), indent=2)
    print('migrated: config from legacy script (canonical %s/%s, %d excluded)'
          % (cfg['canonical_account'][:8], cfg['canonical_org'][:8],
             len(cfg['exclude_accounts'])))
PY
fi

# --- first sync (also auto-detects canonical dir into the config) ---------
/usr/bin/python3 "$SHARE/cc-sync.py" >/dev/null || die "first sync failed — run $SHARE/cc-sync.py by hand to see why"
CANON_ACCOUNT=$(/usr/bin/python3 -c "import json;print(json.load(open('$CONFIG'))['canonical_account'])")
CANON_ORG=$(/usr/bin/python3 -c "import json;print(json.load(open('$CONFIG'))['canonical_org'])")
CANON="$SESSIONS/$CANON_ACCOUNT/$CANON_ORG"
say "canonical dir: $CANON"

# --- LaunchAgent ----------------------------------------------------------
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>$SHARE/cc-sync.py</string>
    </array>
    <key>WatchPaths</key>
    <array>
        <string>$SESSIONS</string>
        <string>$CANON</string>
        <string>$PROJECTS</string>
    </array>
    <key>StartInterval</key>
    <integer>300</integer>
    <key>RunAtLoad</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>60</integer>
    <key>ProcessType</key>
    <string>Background</string>
    <key>LowPriorityIO</key>
    <true/>
    <key>Nice</key>
    <integer>10</integer>
    <key>StandardOutPath</key>
    <string>$HOME/.local/state/cc-sync/launchd.stdout.log</string>
    <key>StandardErrorPath</key>
    <string>$HOME/.local/state/cc-sync/launchd.stderr.log</string>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
say "LaunchAgent loaded: $LABEL"

# --- prove it -------------------------------------------------------------
say ""
if /usr/bin/python3 "$SHARE/verify-cc-session-sync.py"; then
  say ""
  say "cc-sync installed and verified. Chats, renames, and archive state now"
  say "persist across every Claude account on this Mac. Sidebar changes made"
  say "on disk appear after an account switch or app restart."
  case ":$PATH:" in
    *":$BIN:"*) ;;
    *) say "note: add $BIN to your PATH to use cc-sync-now / verify-cc-session-sync" ;;
  esac
else
  die "verifier reported failures — see output above"
fi
