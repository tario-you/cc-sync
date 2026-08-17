#!/usr/bin/env python3
"""Programmatically verify cc-sync end to end. Exit 0 = healthy, 1 = broken.

    verify-cc-session-sync            # human output
    verify-cc-session-sync --quiet    # exit code only

Every link in the chain is exercised, including live round-trip self-tests
that fabricate chats and simulate the ways the Claude desktop app loses
state: clobbering a rename, clobbering an archive flip, restamping a dead
transcript so it looks live, and unarchiving in bulk on an account switch.
If chat sharing "mysteriously" breaks, run this before diagnosing by hand.
"""
import json, os, glob, subprocess, sys, time, uuid, plistlib, datetime, shutil

HOME = os.path.expanduser('~')
SESSIONS = os.path.join(HOME, 'Library/Application Support/Claude/claude-code-sessions')
PROJ = os.path.join(HOME, '.claude/projects')
CONFIG = os.path.join(HOME, '.config/cc-sync/config.json')
SYNC = os.path.join(HOME, '.local/share/cc-sync/cc-sync.py')
STATE = os.path.join(HOME, '.local/state/cc-sync/state.json')
PLIST = os.path.join(HOME, 'Library/LaunchAgents/com.cc-sync.session-registry.plist')
LABEL = 'com.cc-sync.session-registry'
SELFTEST_PROJ = os.path.join(PROJ, '-cc-sync-selftest')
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
    # A chat in a brand-new folder has no pointer until a sync recovers the
    # orphan; its transcript dir under ~/.claude/projects is the only event
    # that announces it. Without this path the chat is invisible in every
    # account's sidebar until the timer fires.
    if PROJ in wp:
        ok('WatchPaths cover the CLI projects dir (new chats sync on sight)')
    else:
        bad('WatchPaths missing the CLI projects dir — a chat in a new folder stays invisible until the timer fires',
            're-run the installer to regenerate the plist')
    interval = pl.get('StartInterval')
    if isinstance(interval, int) and interval <= 300:
        ok(f'timer backstop is {interval}s')
    else:
        bad(f'StartInterval is {interval}s — the worst-case invisible window is that long',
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

# ---------------------------------------------------------------- self-tests
say('')
say('round-trip self-tests (simulated app behavior)')

def fake_id():
    return '00000000-dead-4bed-8000-' + uuid.uuid4().hex[:12]

def ptr_path(tid):
    return os.path.join(CANON, f'local_{tid}.json')

def put_ptr(tid, **over):
    now_ms = int(time.time() * 1000)
    j = {
        'sessionId': f'local_{tid}', 'cliSessionId': tid,
        'cwd': HOME, 'originCwd': HOME,
        'lastFocusedAt': now_ms, 'createdAt': now_ms, 'lastActivityAt': now_ms,
        'isArchived': False, 'title': 'verify-selftest',
        'titleSource': 'user', 'handAuthored': True,
    }
    j.update(over)
    json.dump(j, open(ptr_path(tid), 'w'), indent=2)
    return j

def read_ptr(tid):
    return json.load(open(ptr_path(tid)))

def edit_ptr(tid, **over):
    j = read_ptr(tid)
    j.update(over)
    json.dump(j, open(ptr_path(tid), 'w'), indent=2)
    return j

def put_transcript(tid, idle_s, renamed=None):
    """A transcript whose newest record is idle_s old — but whose FILE is
    stamped right now, exactly as an account switch leaves it."""
    os.makedirs(SELFTEST_PROJ, exist_ok=True)
    p = os.path.join(SELFTEST_PROJ, f'{tid}.jsonl')
    iso = datetime.datetime.utcfromtimestamp(
        time.time() - idle_s).strftime('%Y-%m-%dT%H:%M:%S.000Z')
    recs = [{'type': 'user', 'cwd': HOME, 'gitBranch': 'main', 'timestamp': iso,
             'message': {'role': 'user', 'content': 'cc-sync self-test'}}]
    if renamed:
        recs.append({'type': 'custom-title', 'customTitle': renamed, 'timestamp': iso})
    with open(p, 'w') as fh:
        for rec in recs:
            fh.write(json.dumps(rec) + '\n')
    os.utime(p, None)  # the file looks brand new; its content does not
    return p

def cleanup(*tids):
    for tid in tids:
        try: os.remove(ptr_path(tid))
        except FileNotFoundError: pass
    shutil.rmtree(SELFTEST_PROJ, ignore_errors=True)
    try:
        s = json.load(open(STATE))
        for tid in tids:
            s.get('sessions', s).pop(tid, None)
            s.get('tcache', {}).pop(tid, None)
        json.dump(s, open(STATE, 'w'), indent=2)
    except Exception:
        pass
    run_sync()  # settle

# 1. a stale rewrite must not cost a rename or an archive flip
tid = fake_id()
try:
    now_ms = int(time.time() * 1000)
    put_ptr(tid, title='verify-selftest-renamed')
    run_sync()                                    # records the pin
    edit_ptr(tid, isArchived=True)
    run_sync()                                    # pins the manual archive
    edit_ptr(tid, title='stale generated title', titleSource='generated',
             isArchived=False, lastActivityAt=now_ms - 60000)
    run_sync()
    j = read_ptr(tid)
    if j.get('title') == 'verify-selftest-renamed' and j.get('titleSource') == 'user':
        ok('rename survives a stale app clobber')
    else:
        bad(f'rename NOT restored after clobber (got {j.get("title")!r})')
    if j.get('isArchived') is True:
        ok('archive flip survives a stale app clobber')
    else:
        bad('archive flip NOT restored after clobber')
finally:
    cleanup(tid)

# 2. a restamped transcript must not drag an archived chat back into the sidebar
tid = fake_id()
try:
    old_ms = int((time.time() - 6 * 3600) * 1000)
    put_transcript(tid, idle_s=6 * 3600)
    put_ptr(tid, isArchived=True, title='verify-selftest-archived',
            lastActivityAt=old_ms, lastFocusedAt=old_ms)
    run_sync(); run_sync()
    if read_ptr(tid).get('isArchived') is True:
        ok('archived chat stays archived when its transcript is restamped')
    else:
        bad('a touched transcript unarchived a dead chat',
            'liveness must come from the last record, never the file mtime')
finally:
    cleanup(tid)

# 3. a recovered orphan returns archived, not as a live chat
tid = fake_id()
try:
    put_transcript(tid, idle_s=6 * 3600, renamed='verify-selftest-orphan')
    run_sync()
    if not os.path.exists(ptr_path(tid)):
        bad('orphaned chat was never recovered')
    elif read_ptr(tid).get('isArchived') is True:
        ok('recovered orphan comes back archived, not in the sidebar')
    else:
        bad('recovery put a 6h-idle chat back in the sidebar as active',
            'only chats fresher than recover_active_window_s come back active')
finally:
    cleanup(tid)

# 4. a live orphan does come back to the sidebar
tid = fake_id()
try:
    put_transcript(tid, idle_s=6 * 60, renamed='verify-selftest-live')
    run_sync()
    if os.path.exists(ptr_path(tid)) and read_ptr(tid).get('isArchived') is False:
        ok('recovered orphan with fresh activity comes back active')
    else:
        bad('a chat active minutes ago was not restored to the sidebar')
finally:
    cleanup(tid)

# 5. a bulk unarchive (what an account switch does) is undone
tids = [fake_id() for _ in range(3)]
try:
    for t in tids:
        put_ptr(t, isArchived=True, title=f'verify-selftest-mass-{t[-4:]}')
    run_sync()
    for t in tids:
        edit_ptr(t, isArchived=False)
    run_sync()
    if all(read_ptr(t).get('isArchived') is True for t in tids):
        ok('bulk unarchive on an account switch is undone')
    else:
        bad('archived chats came back after a bulk app rewrite')
finally:
    cleanup(*tids)

# 6. a single deliberate unarchive is honored
tid = fake_id()
try:
    put_ptr(tid, isArchived=True, title='verify-selftest-unarchive')
    run_sync()
    edit_ptr(tid, isArchived=False, lastFocusedAt=int(time.time() * 1000) + 5000)
    run_sync(); run_sync()
    if read_ptr(tid).get('isArchived') is False:
        ok('a deliberate unarchive is left alone')
    else:
        bad('cc-sync re-archived a chat the user unarchived')
finally:
    cleanup(tid)

say('')
say(f'{passed} ok, {failed} failed')
sys.exit(1 if failed else 0)
