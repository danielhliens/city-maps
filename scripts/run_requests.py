"""Runs on GitHub's machines. For every requests/<city>.json: download the Geofabrik region holding the city's box, or the few counties or states that cover it,
cut the box out, and push the result to the branch extract/<city> (one commit, replaced each time, so the repo stays small).
Each branch holds extract.json.gz and status.json. status.json repeats the request's "nonce", so the asker knows the answer is for this request.
A finished extract younger than a week is reused unless the request says "force": true or the box changed."""
import glob, gzip, json, os, re, shutil, signal, subprocess, sys, tempfile, time, traceback
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import osmextract
UA = 'city-maps/1.0 (https://github.com/danielhliens/city-maps)'; WEEK = 7 * 86400; PART = 90_000_000
def git(*a, cwd=None, check=True): return subprocess.run(['git', *a], cwd=cwd, check=check, capture_output=True, text=True).stdout.strip()

def request(path):
    q = json.load(open(path, encoding='utf-8')); cid = q['id']; b = [float(v) for v in q['bbox']]
    if not re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', cid) or os.path.basename(path) != cid + '.json': raise ValueError('bad city id')
    if len(b) != 4 or not (-85 < b[0] < b[2] < 85 and -180 <= b[1] < b[3] <= 180) or b[2] - b[0] > .6 or b[3] - b[1] > 1.5: raise ValueError('bad or too large bbox (south, west, north, east)')
    return cid, b, q

def previous(cid):
    if not git('ls-remote', '--heads', 'origin', f'extract/{cid}'): return None
    git('fetch', '--depth', '1', 'origin', f'+refs/heads/extract/{cid}:refs/remotes/origin/extract/{cid}')
    try: return json.loads(git('show', f'origin/extract/{cid}:status.json'))
    except Exception: return None

def push(cid, status, gz=None, keep=False):
    d = tempfile.mkdtemp(); url = git('remote', 'get-url', 'origin'); git('worktree', 'add', '--detach', d)
    try:
        git('checkout', '--orphan', f'new-{cid}', cwd=d); git('rm', '-rfq', '--cached', '.', cwd=d)
        for f in os.listdir(d):
            if f != '.git': (shutil.rmtree if os.path.isdir(f'{d}/{f}') else os.remove)(f'{d}/{f}')
        if keep:
            for f in git('ls-tree', '--name-only', f'origin/extract/{cid}').split():
                if f.startswith('extract.json.gz'): open(f'{d}/{f}', 'wb').write(subprocess.run(['git', 'show', f'origin/extract/{cid}:{f}'], check=True, capture_output=True).stdout)
        elif gz and os.path.getsize(gz) < PART: shutil.copyfile(gz, f'{d}/extract.json.gz')
        elif gz:      # GitHub takes no file over 100 MB
            with open(gz, 'rb') as i:
                for n, b in enumerate(iter(lambda: i.read(PART), b'')): open(f'{d}/extract.json.gz.{n:02d}', 'wb').write(b)
        json.dump(status, open(f'{d}/status.json', 'w'), indent=1); git('add', '-A', cwd=d); git('commit', '-qm', f'extract: {cid}', cwd=d)
        git('push', '-f', 'origin', f'HEAD:refs/heads/extract/{cid}', cwd=d)
    finally: git('worktree', 'remove', '--force', d, check=False); git('branch', '-D', f'new-{cid}', check=False)

def smaller(pbf, bbox):
    """big regions (all of England is 1.5 GB) are first cut down by osmium-tool, which is much faster; the box leaves room for the wide land-use margin"""
    if os.path.getsize(pbf) < 300e6 or not shutil.which('osmium'): return pbf
    s, w, n, e = bbox; m = osmextract.WIDE + .02; import math; k = m / max(.2, math.cos(math.radians((s + n) / 2)))
    subprocess.run(['osmium', 'extract', '--overwrite', '-s', 'smart', '-S', 'types=any', '-b', f'{w - k},{s - m},{e + k},{n + m}', pbf, '-o', 'small.osm.pbf'], check=True); return 'small.osm.pbf'

def late(*_): raise TimeoutError('the job took too long')
signal.signal(signal.SIGALRM, late); signal.alarm(100 * 60)      # stop before GitHub does, so the asker always gets an answer
for f in glob.glob('cache/*'):      # kept between jobs; old ones go
    if time.time() - os.path.getmtime(f) > WEEK: os.remove(f)

bad = 0; ALL = osmextract.KEYS, osmextract.SPEC
for path in sorted(glob.glob('requests/*.json')):
    cid = None; t = time.time()
    osmextract.KEYS, osmextract.SPEC = ALL      # a request may leave kinds out: "skip": ["building"] makes a light cut, enough to plan a huge city (areas, names, shops, roads, water, parks)
    try:
        cid, bbox, q = request(path)
        if q.get('skip'): osmextract.KEYS = tuple(k for k in ALL[0] if k not in q['skip']); osmextract.SPEC = [k for k in ALL[1] if k not in q['skip']]
        old = previous(cid); nonce = q.get('nonce', '')
        if old and old.get('nonce') == nonce and not old.get('working'): print(cid, 'already answered'); continue
        if old and old.get('ok') and not q.get('force') and old.get('bbox') == bbox and old.get('keys') == osmextract.SPEC and time.time() - old['made'] < WEEK:
            push(cid, dict(old, nonce=nonce, reused=True), keep=True); print(cid, 'reused the extract made this week'); continue
        note = lambda text: push(cid, {'ok': False, 'id': cid, 'nonce': nonce, 'working': text, 'made': int(time.time())})
        note('started'); pbfs = osmextract.get_pbfs(bbox, 'cache', UA, note); t1 = time.time(); note('cutting out the city'); names = ' + '.join(os.path.basename(p).replace('-latest.osm.pbf', '') for p in pbfs)
        osmextract.join([osmextract.cut(smaller(p, bbox), bbox, f'cut{i}.json', meta={'region': os.path.basename(p)}) for i, p in enumerate(pbfs)], 'cut.json'); t2 = time.time()
        with open('cut.json', 'rb') as i, gzip.open('cut.json.gz', 'wb', 6) as o: shutil.copyfileobj(i, o)
        st = {'ok': True, 'id': cid, 'nonce': nonce, 'bbox': bbox, 'keys': osmextract.SPEC, 'made': int(time.time()), 'data_date': min(osmextract.data_date(p) for p in pbfs), 'region': names,
              'region_mb': round(sum(map(os.path.getsize, pbfs)) / 1e6, 1), 'extract_mb': round(os.path.getsize('cut.json.gz') / 1e6, 1), 'seconds': {'download': round(t1 - t, 1), 'cut': round(t2 - t1, 1)}}
        push(cid, st, 'cut.json.gz'); print(json.dumps(st))
    except Exception as e:
        bad += 1; traceback.print_exc()
        if cid: push(cid, {'ok': False, 'id': cid, 'nonce': q.get('nonce', ''), 'error': f'{type(e).__name__}: {e}'[:300], 'made': int(time.time())})
sys.exit(1 if bad else 0)
