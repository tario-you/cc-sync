# cc-sync

Share your Claude Desktop chats — **including renames and archive state** —
across every Claude account on your Mac.

If you run multiple Claude accounts (hitting usage limits and switching, work
+ personal, whatever), the desktop app silos the chat sidebar per account:
switch accounts and your chats, your renames, and your archive choices are
gone. cc-sync merges them into one shared sidebar and keeps it that way,
automatically, for every account you ever sign into.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/tario-you/cc-sync/main/install.sh | bash
```

One command. It installs two small Python scripts (stdlib only, uses the
macOS system `python3`), registers a LaunchAgent, runs the first sync, and
finishes by running a verifier that proves the whole chain works — including
a live self-test. Rerun the same command any time to upgrade.

```bash
verify-cc-session-sync   # prove it works, any time
cc-sync-now              # force a sync right now
bash uninstall.sh        # remove (chats stay merged)
```

## What it does

The app stores the sidebar as pointer files under
`~/Library/Application Support/Claude/claude-code-sessions/<device>/<account>/local_*.json`,
one dir per login. cc-sync:

1. **Merges every account dir into one canonical dir** and replaces the
   others with symlinks. New logins auto-join on the next run (WatchPaths
   fires when a new account dir appears). All accounts now read and write
   the same sidebar.
2. **Makes renames stick.** A rename is durably recorded in the CLI
   transcript (`~/.claude/projects/<proj>/<sessionId>.jsonl`) as a
   `{"type":"custom-title"}` record — the sidebar pointer is just a cache
   that the app rewrites from memory and never re-reads. cc-sync treats the
   transcript as the source of truth, enforces those titles onto the
   pointers, and restores them whenever the app clobbers a pointer with
   stale state (detected by a `lastActivityAt` that went backwards).
3. **Makes archive choices stick.** Archive state exists only in the
   pointers, so it is the first thing lost when the app rewrites, duplicates
   or rebuilds one. cc-sync pins every flip in a state file and applies four
   rules: activity means the timestamp of the last record *inside* the
   transcript, never the file's mtime (an account switch restamps dead
   transcripts, which is how archived chats used to reappear); the auto-sweep
   only ever archives; archiving is always honored, while unarchiving has to
   show user intent (new activity or a focus bump), so a stale rewrite or a
   bulk flip is put back; and cc-sync's own guesses never stick — it
   re-derives them until the app or you take ownership. The sweep (on by
   default; `"auto_archive": false` in the config to disable) archives chats
   idle for 24h and never touches a chat you flipped yourself.
4. **Recovers orphaned chats.** CLI sessions that never got a sidebar entry
   are given one, titled from their transcript rename when present, else
   from the first user message. Recovery restores a chat's existence, not its
   sidebar slot: it comes back **archived** unless it was active in the last
   hour (`"recover_active_window_s"` in the config).

Everything is idempotent and runs from a LaunchAgent (on any change to the
session dirs, the canonical dir, or `~/.claude/projects` — a chat started in
a new folder has no pointer until a sync recovers it, and its transcript dir
is the only event that announces it — plus every 5 minutes as a backstop).
Sidebar changes made on disk become
visible when you switch accounts or restart the app — the app only re-reads
pointers on (re)load.

## Trust, but verify

`verify-cc-session-sync` checks every link: symlink topology, LaunchAgent
health, plist watch paths, sync idempotency, full rename parity between
transcripts and pointers, and six round-trip self-tests that fabricate chats
and replay how the app loses state — a stale rewrite over a rename and an
archive flip, a restamped transcript on a dead chat, an orphan recovered idle
and an orphan recovered live, a bulk unarchive on an account switch, and a
deliberate unarchive that must be left alone. Exit 0 means the system is
healthy end to end — run it whenever something looks off, before debugging by
hand.

## Files

| path | what |
|---|---|
| `~/.local/share/cc-sync/` | the two scripts |
| `~/.config/cc-sync/config.json` | canonical dir + excluded accounts (auto-generated) |
| `~/.local/state/cc-sync/` | rename/archive pins, transcript cache, logs |
| `~/Library/LaunchAgents/com.cc-sync.session-registry.plist` | the LaunchAgent |

## Caveats

- macOS only; needs the Claude desktop app.
- The app holds loaded chats in memory, so a fix that lands on disk shows up
  on the next account switch or app restart.
- If you want certain accounts left siloed, add their UUIDs to
  `exclude_accounts` in the config.

## How this came to be

Reverse-engineered from the desktop app's behavior after "chats shared but
renames and archives kept reverting" bit twice. The full persistence model
(and the three silent failure modes the verifier exists to catch) is
documented in the script docstrings.

MIT license.
