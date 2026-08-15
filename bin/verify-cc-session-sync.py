#!/usr/bin/env python3
"""Programmatically verify cc-sync end to end. Exit 0 = healthy, 1 = broken.

    verify-cc-session-sync            # human output
    verify-cc-session-sync --quiet    # exit code only

Every link in the chain is exercised, including a live round-trip self-test
that simulates the Claude desktop app clobbering a rename + archive flip and
asserts the sync restores both. If chat sharing "mysteriously" breaks, run
this before diagnosing anything by hand.
"""
import json, os, glob, subprocess, sys, time, uuid, plistlib

HOME = os.path.expanduser('~')
SESSIONS = os.path.join(HOME, 'Library/Application Support/Claude/claude-code-sessions')
PROJ = os.path.join(HOME, '.claude/projects')
CONFIG = os.path.join(HOME, '.config/cc-sync/config.json')
SYNC = os.path.join(HOME, '.local/share/cc-sync/cc-sync.py')
STATE = os.path.join(HOME, '.local/state/cc-sync/state.json')
PLIST = os.path.join(HOME, 'Library/LaunchAgents/com.cc-sync.session-registry.plist')
LABEL = 'com.cc-sync.session-registry'
LIVE_GRACE_S = 10 * 60

QUIET = '--quiet' in sys.argv
passed = failed = 0

def ok(msg):
    global passed; passed += 1
    if not QUIET: print(f'  ok    {msg}')

def bad(msg, fix=''):
    global failed; failed += 1
    if not QUIET:
        print(f'  FAIL  {msg}')
        if fix: print(f'        -> {fix}')

def say(msg):
    if not QUIET: print(msg)

def run_sync():
    return subprocess.run(['/usr/bin/python3', SYNC], capture_output=True, text=True)

say('verify-cc-session-sync')
say('')
say('config + registry topology')

try:
    cfg = json.load(open(CONFIG))
    CANON = os.path.join(SESSIONS, cfg['canonical_account'], cfg['canonical_org'])
    EXCLUDE = set(cfg.get('exclude_accounts', []))
    ok('config present')
except Exception as e:
    bad(f'config unreadable ({e})', 'run the sync once to auto-generate it')
    sys.exit(1)

if os.path.isdir(CANON):
    ok('canonical pointer dir exists')
else:
    bad(f'canonical dir missing: {CANON}')
stray = []
for acct in os.listdir(SESSIONS) if os.path.isdir(SESSIONS) else []:
    apath = os.path.join(SESSIONS, acct)
    if not os.path.isdir(apath) or acct in EXCLUDE or acct.startswith('.'):
        continue
    for org in os.listdir(apath):
        opath = os.path.join(apath, org)
        if not os.path.isdir(opath):
            continue
        if os.path.realpath(opath) != os.path.realpath(CANON):
            stray.append(f'{acct}/{org}')
if stray:
    bad(f'{len(stray)} account dir(s) not linked to canonical: {", ".join(stray[:4])}',
        'run cc-sync-now; new logins auto-join on the next run')
else:
    ok('every account/org dir resolves to canonical')

say('')
say('automation')

r = subprocess.run(['launchctl', 'list', LABEL], capture_output=True, text=True)
if r.returncode == 0:
    ok('LaunchAgent loaded')
else:
    bad('LaunchAgent not loaded',
        f'launchctl bootstrap gui/$(id -u) {PLIST}')

try:
    with open(PLIST, 'rb') as fh:
        pl = plistlib.load(fh)
    wp = pl.get('WatchPaths', [])
    if SESSIONS in wp and CANON in wp:
        ok('WatchPaths cover sessions dir and canonical dir')
    else:
        bad('WatchPaths missing the canonical dir — nested pointer writes will not trigger the job',
            're-run the installer to regenerate the plist')
    if pl.get('ProgramArguments', [None, None])[1] == SYNC and os.path.isfile(SYNC):
        ok('plist points at an existing sync script')
    else:
        bad('plist does not point at the sync script')
except Exception as e:
    bad(f'cannot read plist: {e}')

r1 = run_sync()
r2 = run_sync()
if r1.returncode == 0 and r2.returncode == 0:
    ok('sync script exits 0 (twice)')
else:
    bad(f'sync script failed: rc={r1.returncode}/{r2.returncode}',
        (r1.stderr or r2.stderr).strip()[:200])
if r2.returncode == 0 and r2.stdout.strip() == 'no changes':
    ok('sync script is idempotent (second run: no changes)')
else:
    bad(f'second run not idempotent: {r2.stdout.strip()[:120]!r}')

say('')
say('rename parity (transcripts vs sidebar pointers)')

now = time.time()
ctitles = {}
for tp in glob.glob(os.path.join(PROJ, '*/*.jsonl')):
    sid = os.path.basename(tp)[:-6]
    try:
        mt = os.path.getmtime(tp)
        ct = None
        with open(tp, errors='ignore') as fh:
            for line in fh:
                if '"custom-title"' not in line:
                    continue
                try:
                    j = json.loads(line)
                except Exception:
                    continue
                if j.get('type') == 'custom-title' and j.get('customTitle'):
                    ct = j['customTitle']
        if ct:
            ctitles[sid] = (ct, mt)
    except Exception:
        continue
ptr = {}
for f in glob.glob(os.path.join(CANON, 'local_*.json')):
    try:
        j = json.load(open(f))
        ptr[j.get('cliSessionId')] = (j.get('title'), j.get('titleSource'))
    except Exception:
        pass
dead = {os.path.basename(f)[len('deleted_'):].replace('.json', '')
        for f in glob.glob(os.path.join(CANON, 'deleted_*'))}
broken = []
for sid, (ct, mt) in ctitles.items():
    if sid in dead or now - mt < LIVE_GRACE_S:
        continue  # deleted chats stay dead; live sessions get grace
    p = ptr.get(sid)
    if p is None:
        broken.append(f'{sid}: renamed {ct!r} but NO pointer')
    elif p[0] != ct and p[1] != 'user':
        broken.append(f'{sid}: transcript says {ct!r}, pointer says {p[0]!r} ({p[1]})')
if broken:
    bad(f'{len(broken)} rename(s) not reflected in the sidebar', broken[0])
else:
    ok(f'all {len(ctitles)} transcript renames reflected in pointers (or live-session grace)')

say('')
say('round-trip self-test (simulated app clobber)')

tid = '00000000-dead-4bed-8000-' + uuid.uuid4().hex[:12]
tf = os.path.join(CANON, f'local_{tid}.json')
now_ms = int(time.time() * 1000)
base = {
    'sessionId': f'local_{tid}', 'cliSessionId': tid,
    'cwd': HOME, 'originCwd': HOME,
    'lastFocusedAt': now_ms, 'createdAt': now_ms, 'lastActivityAt': now_ms,
    'isArchived': False, 'title': 'verify-selftest-renamed',
    'titleSource': 'user', 'handAuthored': True,
}
try:
    json.dump(base, open(tf, 'w'), indent=2)
    run_sync()                           # records the pin
    j = json.load(open(tf)); j['isArchived'] = True
    json.dump(j, open(tf, 'w'), indent=2)
    run_sync()                           # pins the manual archive
    j = json.load(open(tf))
    j.update(title='stale generated title', titleSource='generated',
             isArchived=False, lastActivityAt=now_ms - 60000)
    json.dump(j, open(tf, 'w'), indent=2)
    run_sync()
    j = json.load(open(tf))
    if j.get('title') == 'verify-selftest-renamed' and j.get('titleSource') == 'user':
        ok('rename survives a stale app clobber')
    else:
        bad(f'rename NOT restored after clobber (got {j.get("title")!r})')
    if j.get('isArchived') is True:
        ok('manual archive flip survives a stale app clobber')
    else:
        bad('manual archive flip NOT restored after clobber')
finally:
    try: os.remove(tf)
    except FileNotFoundError: pass
    try:
        s = json.load(open(STATE))
        s.get('sessions', s).pop(tid, None)
        json.dump(s, open(STATE, 'w'), indent=2)
    except Exception: pass
    run_sync()  # settle

say('')
say(f'{passed} ok, {failed} failed')
sys.exit(1 if failed else 0)
