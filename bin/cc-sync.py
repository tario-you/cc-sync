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
 - ARCHIVE STATE. isArchived lives only in the pointer. Manual flips are
   pinned in a state file and always win; an optional 24h auto-sweep tidies
   chats the user never touched.

Config: ~/.config/cc-sync/config.json   (auto-generated on first run)
State:  ~/.local/state/cc-sync/state.json
Log:    ~/.local/state/cc-sync/sync.log

Runs from LaunchAgent com.cc-sync.session-registry (WatchPaths + every 15
min). Idempotent; safe to run by hand any time (`cc-sync-now`). Verify the
whole chain with `verify-cc-session-sync`.
"""
import json, os, glob, sys, time, datetime

HOME = os.path.expanduser('~')
SESSIONS = os.path.join(HOME, 'Library/Application Support/Claude/claude-code-sessions')
PROJ = os.path.join(HOME, '.claude/projects')
CONFIG = os.path.join(HOME, '.config/cc-sync/config.json')
STATE_DIR = os.path.join(HOME, '.local/state/cc-sync')
STATE = os.path.join(STATE_DIR, 'state.json')
LOG = os.path.join(STATE_DIR, 'sync.log')
ACTIVE_WINDOW_S = 24 * 3600
LIVE_GRACE_S = 5 * 60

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

def custom_title_index(tindex, tcache):
    """sid -> latest customTitle from the transcript. mtime-cached so the
    (potentially multi-GB) transcript corpus is only rescanned on change."""
    out = {}
    for sid, (tp, m) in tindex.items():
        c = tcache.get(sid)
        if c and c.get('m') == m:
            if c.get('ct'):
                out[sid] = c['ct']
            continue
        ct = None
        try:
            with open(tp, errors='ignore') as fh:
                for line in fh:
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
        tcache[sid] = {'m': m, 'ct': ct}
        if ct:
            out[sid] = ct
    for sid in list(tcache):
        if sid not in tindex:
            del tcache[sid]
    return out

def recover_orphans(ptrs, tindex, ctitles, dead):
    now = time.time()
    pointed = {j.get('cliSessionId') for j in ptrs.values()}
    for sid, (tp, m) in tindex.items():
        if sid in pointed or sid in dead:
            continue
        age = now - m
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
        ptr = {
            'sessionId': f'local_{sid}',
            'cliSessionId': sid,
            'cwd': cwd or os.path.dirname(tp),
            'originCwd': cwd or '',
            'lastFocusedAt': int(m * 1000),
            'createdAt': int(created or m * 1000),
            'lastActivityAt': int(m * 1000),
            'isArchived': age > ACTIVE_WINDOW_S,
            'title': title,
            'titleSource': tsrc,
            'handAuthored': True,
        }
        if branch:
            ptr['branch'] = branch
        write_ptr(os.path.join(CANON, f'local_{sid}.json'), ptr)
        log(f'recovered orphan {sid} ({title[:40]!r})')

def dedupe(ptrs):
    by_cli = {}
    for f, j in ptrs.items():
        cid = j.get('cliSessionId')
        if cid:
            by_cli.setdefault(cid, []).append((f, j))
    for cid, group in by_cli.items():
        if len(group) < 2:
            continue
        app_written = [g for g in group if not g[1].get('handAuthored')]
        if app_written:
            for f, j in group:
                if j.get('handAuthored'):
                    if j.get('titleSource') == 'user':
                        kf, kj = app_written[0]
                        if kj.get('titleSource') != 'user':
                            kj['title'] = j['title']
                            kj['titleSource'] = 'user'
                            write_ptr(kf, kj)
                            log(f'carried user title to surviving pointer for {cid}')
                    os.remove(f)
                    del ptrs[f]
                    log(f'deduped hand-authored pointer for {cid}')

def reconcile(ptrs, ctitles, state):
    """Pin renames + manual archive flips; enforce pins; detect stale app
    clobbers via a backwards lastActivityAt."""
    sess = state['sessions']
    for f, j in ptrs.items():
        cid = j.get('cliSessionId')
        if not cid:
            continue
        s = sess.setdefault(cid, {})
        dirty = False
        la = j.get('lastActivityAt', 0)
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
        if 'archived' not in s:
            s['archived'] = cur
            s['archivedBy'] = 'observed'
        elif cur != s['archived']:
            if stale_write and s.get('archivedBy') == 'manual':
                j['isArchived'] = s['archived']  # clobber: restore intent
                dirty = True
                log(f'restored manual {"archive" if s["archived"] else "unarchive"} of {j.get("title", "?")[:40]!r}')
            else:
                s['archived'] = cur
                s['archivedBy'] = 'manual'
                log(f'pinned manual {"archive" if cur else "unarchive"} of {j.get("title", "?")[:40]!r}')

        if la > s.get('la', 0):
            s['la'] = la
        if dirty:
            write_ptr(f, j)

def archive_sweep(ptrs, tindex, state):
    if not CFG.get('auto_archive', True):
        return
    sess = state['sessions']
    now_ms = time.time() * 1000
    cutoff = now_ms - ACTIVE_WINDOW_S * 1000
    for f, j in ptrs.items():
        cid = j.get('cliSessionId')
        s = sess.get(cid, {}) if cid else {}
        if s.get('archivedBy') == 'manual':
            continue  # user decided; the sweep never overrides a human
        tm = tindex.get(cid, (None, 0))[1] * 1000
        recent = max(j.get('lastActivityAt', 0), tm)
        want = recent < cutoff
        if j.get('isArchived', False) != want:
            j['isArchived'] = want
            write_ptr(f, j)
            if cid:
                s = sess.setdefault(cid, {})
                s['archived'] = want
                s['archivedBy'] = 'auto'
            log(f'{"archived" if want else "unarchived"} {j.get("title", "?")[:40]!r}')

def main():
    merge_and_link()
    state = load_state()
    tindex = transcript_index()
    ctitles = custom_title_index(tindex, state['tcache'])
    dead = deleted_ids()
    ptrs = load_pointers()
    recover_orphans(ptrs, tindex, ctitles, dead)
    ptrs = load_pointers()
    dedupe(ptrs)
    reconcile(ptrs, ctitles, state)
    archive_sweep(ptrs, tindex, state)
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
