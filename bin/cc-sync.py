#!/usr/bin/env python3
"""cc-sync — share Claude Desktop chats (with renames and archive state)
across every account on this Mac.

The Claude desktop app silos its chat sidebar per login account under
~/Library/Application Support/Claude/claude-code-sessions/<device>/<account>/.
cc-sync merges every account dir into one canonical dir and replaces the
others with symlinks, so all accounts see the same chats. It also repairs the
two things the app loses along the way:

 - RENAMES. A rename is appended to the CLI transcript
   (~/.claude/projects/<proj>/<sessionId>.jsonl) as a
   {"type":"custom-title"} record — that record is the durable source of
   truth. The sidebar pointer file is a lossy cache the app rewrites from
   memory (and it never re-reads a pointer it already loaded). cc-sync
   enforces transcript titles onto pointers and restores them when the app
   clobbers a pointer with stale state (detected via a backwards
   lastActivityAt).
 - ARCHIVE STATE. isArchived lives only in the pointer, so it is the first
   thing lost when a pointer is rewritten, duplicated, or rebuilt.

The archive rules, in order of authority:

 1. ACTIVITY IS THE LAST RECORD IN THE TRANSCRIPT, NEVER THE FILE MTIME.
    Transcript files get touched without being written — an account switch
    restamped 7 of them here while their newest message was 15h old. Every
    liveness decision reads the timestamp of the last record inside the
    file, plus the pointer's own lastActivityAt/lastFocusedAt.
 2. THE SWEEP ONLY ARCHIVES. A chat leaves the archive when the user says
    so, never because a file looked fresh.
 3. ARCHIVING IS ALWAYS HONORED; UNARCHIVING MUST SHOW USER INTENT — new
    activity or a focus bump. An unexplained unarchive is restored when it
    arrives on a stale write (backwards lastActivityAt) or as part of a
    mass flip (>= MASS_UNARCHIVE chats at once), which is what an app
    clobber looks like and what a human never does.
 4. CC-SYNC'S OWN GUESSES NEVER STICK. A pointer it recovered is re-derived
    every run until the app or the user takes ownership of it, so a wrong
    guess self-heals instead of squatting in the sidebar forever.

Config: ~/.config/cc-sync/config.json   (auto-generated on first run)
State:  ~/.local/state/cc-sync/state.json
Log:    ~/.local/state/cc-sync/sync.log

Runs from LaunchAgent com.cc-sync.session-registry (WatchPaths on the sessions
dir, the canonical dir, and ~/.claude/projects, + every 5 min as a backstop).
Idempotent; safe to run by hand any time (`cc-sync-now`). Verify the
whole chain with `verify-cc-session-sync`.
"""
import json, os, glob, re, sys, time, datetime

HOME = os.path.expanduser('~')
SESSIONS = os.path.join(HOME, 'Library/Application Support/Claude/claude-code-sessions')
PROJ = os.path.join(HOME, '.claude/projects')
CONFIG = os.path.join(HOME, '.config/cc-sync/config.json')
STATE_DIR = os.path.join(HOME, '.local/state/cc-sync')
STATE = os.path.join(STATE_DIR, 'state.json')
LOG = os.path.join(STATE_DIR, 'sync.log')
ACTIVE_WINDOW_S = 24 * 3600   # sweep: tidy chats idle longer than this
RECOVER_ACTIVE_S = 3600       # recovery: only a chat this fresh returns to the sidebar
LIVE_GRACE_S = 5 * 60         # newer than this: the app will write its own pointer
MASS_UNARCHIVE = 3            # this many unexplained unarchives at once = app clobber
TS_RE = re.compile(r'"timestamp"\s*:\s*"([^"]+)"')

changes = []

def log(msg):
    changes.append(msg)

def org_dirs():
    """Yield (account, org, path) for every account/org dir."""
    if not os.path.isdir(SESSIONS):
        return
    for acct in sorted(os.listdir(SESSIONS)):
        apath = os.path.join(SESSIONS, acct)
        if not os.path.isdir(apath) or acct.startswith('.'):
            continue
        for org in sorted(os.listdir(apath)):
            opath = os.path.join(apath, org)
            if os.path.isdir(opath):
                yield acct, org, opath

def load_config():
    """Load config; auto-detect the canonical dir on first run.

    Detection: if any org dir is already a symlink, its target is canonical.
    Otherwise the real org dir holding the most local_*.json pointers wins."""
    try:
        cfg = json.load(open(CONFIG))
        if cfg.get('canonical_account') and cfg.get('canonical_org'):
            return cfg
    except Exception:
        cfg = {}
    best = None
    for acct, org, opath in org_dirs():
        if os.path.islink(opath):
            tgt = os.path.realpath(opath)
            parts = tgt.rstrip('/').split('/')
            if len(parts) >= 2 and os.path.isdir(tgt):
                cfg.update(canonical_account=parts[-2], canonical_org=parts[-1])
                best = None
                break
        else:
            n = len(glob.glob(os.path.join(opath, 'local_*.json')))
            if best is None or n > best[0]:
                best = (n, acct, org)
    if 'canonical_account' not in cfg:
        if best is None:
            print('FATAL: no Claude desktop session dirs found under', SESSIONS,
                  file=sys.stderr)
            print('Is the Claude desktop app installed and signed in?', file=sys.stderr)
            sys.exit(1)
        cfg.update(canonical_account=best[1], canonical_org=best[2])
    cfg.setdefault('exclude_accounts', [])
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    with open(CONFIG, 'w') as fh:
        json.dump(cfg, fh, indent=2)
    log(f'config: canonical = {cfg["canonical_account"]}/{cfg["canonical_org"]}')
    return cfg

CFG = load_config()
CANON = os.path.join(SESSIONS, CFG['canonical_account'], CFG['canonical_org'])
EXCLUDE_ACCOUNTS = set(CFG.get('exclude_accounts', []))
RECOVER_S = CFG.get('recover_active_window_s', RECOVER_ACTIVE_S)

def merge_and_link():
    if not os.path.isdir(CANON):
        print('FATAL: canonical dir missing:', CANON, file=sys.stderr)
        sys.exit(1)
    for acct, org, opath in list(org_dirs()):
        if acct in EXCLUDE_ACCOUNTS or os.path.islink(opath):
            continue
        if os.path.realpath(opath) == os.path.realpath(CANON):
            continue
        merged = 0
        for f in glob.glob(os.path.join(opath, 'local_*.json')):
            dest = os.path.join(CANON, os.path.basename(f))
            if not os.path.exists(dest):
                os.rename(f, dest)
                merged += 1
            else:
                os.remove(f)
        for f in glob.glob(os.path.join(opath, '*')):
            dest = os.path.join(CANON, os.path.basename(f))
            if not os.path.exists(dest):
                os.rename(f, dest)
        import shutil
        shutil.rmtree(opath)
        os.symlink(CANON, opath)
        log(f'linked {acct}/{org} -> canonical (merged {merged} pointers)')

def load_state():
    try:
        s = json.load(open(STATE))
    except Exception:
        return {'sessions': {}, 'tcache': {}}
    if 'sessions' not in s:
        s = {'sessions': s, 'tcache': {}}
    s.setdefault('tcache', {})
    return s

def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE + '.tmp'
    with open(tmp, 'w') as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, STATE)

def write_ptr(f, j):
    with open(f, 'w') as fh:
        json.dump(j, fh, indent=2)

def load_pointers():
    ptrs = {}
    for f in glob.glob(os.path.join(CANON, 'local_*.json')):
        try:
            ptrs[f] = json.load(open(f))
        except Exception:
            pass
    return ptrs

def deleted_ids():
    ids = set()
    for f in glob.glob(os.path.join(CANON, 'deleted_*')):
        ids.add(os.path.basename(f)[len('deleted_'):].replace('.json', ''))
    return ids

def transcript_index():
    idx = {}
    if not os.path.isdir(PROJ):
        return idx
    for d in os.listdir(PROJ):
        p = os.path.join(PROJ, d)
        if not os.path.isdir(p):
            continue
        for f in os.listdir(p):
            if f.endswith('.jsonl'):
                sid = f[:-6]
                full = os.path.join(p, f)
                m = os.path.getmtime(full)
                if sid not in idx or m > idx[sid][1]:
                    idx[sid] = (full, m)
    return idx

def scan_transcripts(tindex, tcache):
    """One cached pass per transcript -> (custom titles, real activity).

    Activity is the timestamp of the LAST record in the file, not the file's
    mtime: transcripts get restamped by things that write nothing (an account
    switch restamped 15h-old chats here), and a lying mtime is what dragged
    dead chats back into the sidebar. A file with no parseable timestamp
    reports no activity — unknown means idle, never fresh."""
    ctitles, activity = {}, {}
    for sid, (tp, m) in tindex.items():
        c = tcache.get(sid)
        if c and c.get('m') == m and 'ts' in c:
            if c.get('ct'):
                ctitles[sid] = c['ct']
            if c['ts']:
                activity[sid] = c['ts']
            continue
        ct, last_line = None, None
        try:
            with open(tp, errors='ignore') as fh:
                for line in fh:
                    if '"timestamp"' in line:
                        last_line = line
                    if '"custom-title"' not in line:
                        continue
                    try:
                        j = json.loads(line)
                    except Exception:
                        continue
                    if j.get('type') == 'custom-title' and j.get('customTitle'):
                        ct = j['customTitle']  # keep the LAST one
        except Exception:
            continue
        ts = 0
        if last_line:
            hit = TS_RE.search(last_line)
            if hit:
                try:
                    ts = datetime.datetime.fromisoformat(
                        hit.group(1).replace('Z', '+00:00')).timestamp()
                except Exception:
                    ts = 0
        tcache[sid] = {'m': m, 'ct': ct, 'ts': ts}
        if ct:
            ctitles[sid] = ct
        if ts:
            activity[sid] = ts
    for sid in list(tcache):
        if sid not in tindex:
            del tcache[sid]
    return ctitles, activity

def touched_at(j, activity):
    """Newest evidence a human was in this chat: a message in the transcript,
    or the app's own record of activity/focus. Seconds since the epoch."""
    return max(activity.get(j.get('cliSessionId'), 0),
               j.get('lastActivityAt', 0) / 1000.0,
               j.get('lastFocusedAt', 0) / 1000.0)

def recover_orphans(ptrs, tindex, ctitles, activity, dead):
    """Give a sidebar entry back to a chat whose pointer vanished.

    Recovery restores the chat's existence, not its sidebar slot: it comes
    back ARCHIVED unless it is genuinely fresh. Guessing "active" from a
    stale file is how 33 dead chats once reappeared as live ones."""
    now = time.time()
    pointed = {j.get('cliSessionId') for j in ptrs.values()}
    for sid, (tp, m) in tindex.items():
        if sid in pointed or sid in dead:
            continue
        age = now - activity.get(sid, 0)
        if age < LIVE_GRACE_S:
            continue  # likely live; the app will flush its own pointer
        renamed = sid in ctitles
        if age > ACTIVE_WINDOW_S and not renamed:
            continue  # old and never renamed: not worth resurrecting
        cwd = branch = first_user = None
        created = None
        try:
            with open(tp, errors='ignore') as fh:
                for line in fh:
                    try:
                        j = json.loads(line)
                    except Exception:
                        continue
                    if cwd is None and j.get('cwd'):
                        cwd = j['cwd']
                    if branch is None and j.get('gitBranch'):
                        branch = j['gitBranch']
                    if created is None and j.get('timestamp'):
                        try:
                            created = datetime.datetime.fromisoformat(
                                j['timestamp'].replace('Z', '+00:00')).timestamp() * 1000
                        except Exception:
                            pass
                    if first_user is None and j.get('type') == 'user':
                        c = (j.get('message') or {}).get('content')
                        if isinstance(c, str):
                            txt = c
                        elif isinstance(c, list):
                            txt = ' '.join(x.get('text', '') for x in c
                                           if isinstance(x, dict) and x.get('type') == 'text')
                        else:
                            txt = ''
                        txt = txt.strip()
                        if txt and not txt.startswith('<'):
                            first_user = txt
                    if cwd and branch and created and first_user:
                        break
        except Exception:
            continue
        if first_user is None and not renamed:
            continue  # no real user turn yet; probably noise
        if renamed:
            title, tsrc = ctitles[sid], 'user'
        else:
            title, tsrc = first_user.split('\n')[0][:60], 'generated'
        seen = int((activity.get(sid) or m) * 1000)
        archived = age > RECOVER_S
        ptr = {
            'sessionId': f'local_{sid}',
            'cliSessionId': sid,
            'cwd': cwd or os.path.dirname(tp),
            'originCwd': cwd or '',
            'lastFocusedAt': seen,
            'createdAt': int(created or seen),
            'lastActivityAt': seen,
            'isArchived': archived,
            'title': title,
            'titleSource': tsrc,
            'handAuthored': True,
        }
        if branch:
            ptr['branch'] = branch
        write_ptr(os.path.join(CANON, f'local_{sid}.json'), ptr)
        log(f'recovered orphan {sid} ({title[:40]!r}) '
            f'{"archived" if archived else "active"}')

def dedupe(ptrs):
    """One chat, one pointer. A second pointer for the same cliSessionId is a
    resurrection route — it arrives with isArchived reset — so the newest
    survives, carrying any user title, and the rest are removed."""
    by_cli = {}
    for f, j in ptrs.items():
        cid = j.get('cliSessionId')
        if cid:
            by_cli.setdefault(cid, []).append((f, j))
    for cid, group in by_cli.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda g: (not g[1].get('handAuthored'),
                                  g[1].get('lastActivityAt', 0)))
        kf, kj = group[-1]
        user_title = next((j['title'] for f, j in group
                           if j.get('titleSource') == 'user' and j.get('title')), None)
        if user_title and kj.get('title') != user_title:
            kj['title'] = user_title
            kj['titleSource'] = 'user'
            write_ptr(kf, kj)
            log(f'carried user title to surviving pointer for {cid}')
        for f, j in group[:-1]:
            os.remove(f)
            del ptrs[f]
            log(f'deduped {"hand-authored" if j.get("handAuthored") else "duplicate"} '
                f'pointer for {cid}')

def reconcile(ptrs, ctitles, activity, state):
    """Pin renames and archive intent; undo the app's clobbers.

    Archiving is always the user's call. Unarchiving needs evidence — new
    activity or a focus bump — because the app resets isArchived whenever it
    rewrites a pointer from stale memory, and that is what puts dead chats
    back in the sidebar."""
    sess = state['sessions']
    unexplained = []
    for f, j in ptrs.items():
        cid = j.get('cliSessionId')
        if not cid:
            continue
        s = sess.setdefault(cid, {})
        dirty = False
        la = j.get('lastActivityAt', 0)
        lf = j.get('lastFocusedAt', 0)
        stale_write = la < s.get('la', 0)  # app rewrote from stale memory
        ct = ctitles.get(cid)
        # "new" only when a DIFFERENT value was recorded before — a ct seen
        # for the first time is history, not a fresh user action
        ct_is_new = ct is not None and 'ct' in s and ct != s['ct']
        if ct is not None:
            s['ct'] = ct

        # --- title pin: newest user intent wins ---
        if ct_is_new and s.get('title') is not None:
            s['title'] = ct  # rename arrived via the transcript
        if j.get('titleSource') == 'user' and not stale_write:
            if s.get('title') is None:
                # first sighting: an existing pointer user-title beats a
                # stale transcript custom-title
                s['title'] = j.get('title')
            elif j.get('title') != s['title'] and not ct_is_new:
                s['title'] = j.get('title')  # fresh in-app rename
        if s.get('title') is None and ct is not None:
            s['title'] = ct  # first sighting of a transcript rename
        if s.get('title') is not None and (
                j.get('title') != s['title'] or j.get('titleSource') != 'user'):
            j['title'] = s['title']
            j['titleSource'] = 'user'
            dirty = True
            log(f'enforced title {s["title"][:40]!r} for {cid}')

        # --- archive pin ---
        cur = bool(j.get('isArchived', False))
        prev = s.get('archived')
        if prev is None:
            s['archived'] = cur
            s['archivedBy'] = 'observed'
        elif cur != prev:
            if cur:
                s['archived'] = True   # archiving is always the user's call
                s['archivedBy'] = 'manual'
                log(f'pinned manual archive of {j.get("title", "?")[:40]!r}')
            elif la > s.get('la', 0) or lf > s.get('lf', 0):
                s['archived'] = False  # they touched it: a real unarchive
                s['archivedBy'] = 'manual'
                log(f'pinned manual unarchive of {j.get("title", "?")[:40]!r}')
            elif stale_write:
                j['isArchived'] = True  # clobber written from stale memory
                dirty = True
                log(f'restored archive of {j.get("title", "?")[:40]!r} (stale write)')
            else:
                unexplained.append((f, j, s))

        if la > s.get('la', 0):
            s['la'] = la
        if lf > s.get('lf', 0):
            s['lf'] = lf
        if dirty:
            write_ptr(f, j)

    # A human unarchives one chat at a time; the app clobbers in bulk.
    if len(unexplained) >= MASS_UNARCHIVE:
        for f, j, s in unexplained:
            j['isArchived'] = True
            write_ptr(f, j)
        log(f'restored archive of {len(unexplained)} chats (mass clobber)')
    else:
        for f, j, s in unexplained:
            s['archived'] = False
            s['archivedBy'] = 'manual'
            log(f'pinned manual unarchive of {j.get("title", "?")[:40]!r}')

def archive_sweep(ptrs, activity, state):
    """Tidy chats nobody has touched. The sweep NEVER unarchives — a chat
    leaves the archive only when the user says so. Pointers cc-sync recovered
    are held to the recovery window until the app or the user owns them, so a
    wrong guess ages out instead of squatting in the sidebar."""
    if not CFG.get('auto_archive', True):
        return
    sess = state['sessions']
    now = time.time()
    for f, j in ptrs.items():
        cid = j.get('cliSessionId')
        s = sess.get(cid, {}) if cid else {}
        if s.get('archivedBy') == 'manual' or j.get('isArchived', False):
            continue
        window = RECOVER_S if j.get('handAuthored') else ACTIVE_WINDOW_S
        if now - touched_at(j, activity) > window:
            j['isArchived'] = True
            write_ptr(f, j)
            if cid:
                s = sess.setdefault(cid, {})
                s['archived'] = True
                s['archivedBy'] = 'auto'
            log(f'archived {j.get("title", "?")[:40]!r}')

def main():
    merge_and_link()
    state = load_state()
    tindex = transcript_index()
    ctitles, activity = scan_transcripts(tindex, state['tcache'])
    dead = deleted_ids()
    ptrs = load_pointers()
    recover_orphans(ptrs, tindex, ctitles, activity, dead)
    ptrs = load_pointers()
    dedupe(ptrs)
    reconcile(ptrs, ctitles, activity, state)
    archive_sweep(ptrs, activity, state)
    save_state(state)
    os.makedirs(STATE_DIR, exist_ok=True)
    if changes:
        stamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        try:
            if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
                os.rename(LOG, LOG + '.1')
        except Exception:
            pass
        with open(LOG, 'a') as fh:
            for c in changes:
                fh.write(f'{stamp} {c}\n')
        for c in changes:
            print(c)
    else:
        print('no changes')

if __name__ == '__main__':
    main()
