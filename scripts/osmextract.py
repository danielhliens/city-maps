"""osmextract.py: answer the pipeline's Overpass queries from a local OpenStreetMap extract (.osm.pbf), no Overpass needed.
  find_region(bbox)          smallest Geofabrik region whose shape contains the box (download.geofabrik.de/index-v1.json)
  find_regions(bbox)         the same, or the few smaller regions inside it that cover the box together, when that is a much smaller download
  get_pbfs(bbox, cache)      downloads them once each; a cached file younger than a week is reused
  join(cuts, out)            puts the cuts of several regions together
  cut(pbf, bbox, out)        cuts the box out of the extract into one small JSON file
  Extract(out).query(ql)     same JSON as Overpass for the query shapes the pipeline uses:
                             node|way|relation|nwr ["k"="v"] ["k"~"regex"] ["k"] (s,w,n,e) or relation(ID);  out | out geom | out center [bb] [tags]
An unsupported query raises Unsupported, and the caller falls back to Overpass.
Needs: pip install osmium shapely"""
import json, os, re, sys, time, urllib.request
MAX_AGE = 7 * 86400
INDEX = 'https://download.geofabrik.de/index-v1.json'
KEYS = ('highway', 'waterway', 'natural', 'leisure', 'shop', 'amenity', 'boundary', 'place', 'building', 'railway', 'landuse', 'aeroway')
WIDE_KEYS = ('landuse', 'natural'); WIDE = .09      # countryside is kept for a wider box (degrees of latitude), for the zoomed-out pictures
SPEC = [*KEYS, f'wide={WIDE}']                      # what a cut holds: a cached cut with another spec is made again
class Unsupported(Exception): pass

def fresh(f): return os.path.exists(f) and time.time() - os.path.getmtime(f) < MAX_AGE
def _get(url, f, ua, timeout=60):
    tries = 6 if os.environ.get('GITHUB_ACTIONS') else 1      # GitHub's machines now and then lose the network for a moment; a chat workspace is simply blocked, so it does not wait
    for k in range(tries):
        try: return _get1(url, f, ua, timeout)
        except Exception as ex:
            if k == tries - 1: raise
            print(f'  {type(ex).__name__}: {str(ex)[:120]}; trying again in {15 * 2 ** k} s', flush=True); time.sleep(15 * 2 ** k)
def _get1(url, f, ua, timeout):
    """one download to f (through a .part file, so a broken download is never mistaken for a finished one)"""
    with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': ua}), timeout=timeout) as r, open(f + '.part', 'wb') as o:
        want = int(r.headers.get('Content-Length') or 0); got = 0
        while True:
            b = r.read(1 << 20)
            if not b: break
            o.write(b); got += len(b)
    if want and got != want: raise OSError(f'{url}: got {got} of {want} bytes')
    os.replace(f + '.part', f); return f

def find_region(bbox, index):
    from shapely.geometry import box, shape
    s, w, n, e = bbox; b = box(w, s, e, n); best = None
    for ft in index['features']:
        if not ft.get('geometry') or 'pbf' not in ft['properties'].get('urls', {}): continue
        g = shape(ft['geometry'])
        if g.contains(b) and (best is None or g.area < best[0]): best = (g.area, ft['properties'])
    return best and best[1]

def size(url, ua):
    for k in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': ua}, method='HEAD'), timeout=40) as r: return int(r.headers.get('Content-Length') or 0)
        except Exception:
            if k == 3: raise
            time.sleep(10 * (k + 1))
def find_regions(bbox, index, sz, say=print):
    """[properties] of the regions to download. sz(url) gives a region's size. A city on a county line would otherwise need the whole country"""
    from shapely.geometry import box, shape
    from shapely.ops import unary_union
    top = find_region(bbox, index)
    if not top: return []
    s, w, n, e = bbox; b = box(w, s, e, n); F = [dict(f['properties'], g=shape(f['geometry']).buffer(0)) for f in index['features'] if f.get('geometry') and 'pbf' in f['properties'].get('urls', {})]
    home = next(f for f in F if f['id'] == top['id'])['g'].intersection(b.buffer(.02, join_style=2)); part = lambda f: f['g'].intersection(home).area / home.area
    cover = lambda q: unary_union([f['g'] for f in q]).intersection(home).area / home.area if q else 0
    whole = next(f for f in F if f['id'] == top['id'])['g'].area
    def made_of_parts(f):      # England is only its counties: they tile its land, and what they leave out is sea
        q = [g['g'] for g in F if g['g'].area < .8 * f['g'].area and g['g'].intersects(f['g']) and g['g'].intersection(f['g']).area > .9 * g['g'].area]
        return len(q) > 1 and unary_union(q).intersection(f['g']).area > .7 * f['g'].area
    near = sorted((f for f in F if f['g'].intersects(home) and part(f) > 0 and f['g'].area < .8 * whole and not made_of_parts(f)), key=lambda f: f['g'].area); L, c0 = [], 0      # smallest first, whatever country or folder they are listed under
    for f in near:
        c1 = cover(L + [f])
        if c1 > c0 + .0005: L.append(f); c0 = c1
        if c0 >= .9999: break
    say(f'{top["id"]} holds the whole box; smaller regions cover {c0:.2%}: ' + ', '.join(f'{f["id"]} {part(f):.1%}' for f in L))
    if c0 < .85: return [top]
    for f in sorted(L, key=lambda f: -f['g'].area):      # leave out any region the others do without
        rest = [q for q in L if q is not f]
        if rest and cover(rest) >= c0 - .0005: L = rest
    if len(L) > 12: return [top]
    a, c = sum(sz(f['urls']['pbf']) for f in L), sz(top['urls']['pbf']); say(f'{top["name"]} is {c / 1e6:.0f} MB; {", ".join(f["name"] for f in L)} together {a / 1e6:.0f} MB')
    return [{k: v for k, v in f.items() if k != 'g'} for f in L] if a and a < .7 * c else [top]

def join(cuts, out):
    """one cut from several: everything once, and shapes that cross a region's edge get the pieces each region has"""
    if len(cuts) == 1: os.replace(cuts[0], out); return out
    D = [json.load(open(c, encoding='utf-8')) for c in cuts]; r = dict(D[0]); r['meta'] = dict(D[0]['meta'], data_date=min(d['meta'].get('data_date', '') for d in D), region=' + '.join(d['meta'].get('region', '') for d in D))
    for k in ('node', 'way', 'relation'):
        seen = {}
        for d in D:
            for q in d[k]:
                o = seen.get(q[0])
                if o is None: seen[q[0]] = q
                elif k == 'way' and len(q[2]) > len(o[2]): seen[q[0]] = q
                elif k == 'relation':
                    have = {(m[0], m[1]): m[3] for m in q[2] if m[3]}
                    for m in o[2]:
                        if not m[3]: m[3] = have.get((m[0], m[1]))
        r[k] = [seen[i] for i in sorted(seen)]
    json.dump(r, open(out + '.part', 'w', encoding='utf-8')); os.replace(out + '.part', out); print(f'  joined {len(cuts)} regions: {len(r["node"])} points, {len(r["way"])} lines and shapes, {len(r["relation"])} relations'); return out

def get_pbfs(bbox, cache, ua, note=lambda t: None):
    os.makedirs(cache, exist_ok=True); ix = f'{cache}/geofabrik_index.json'
    if not fresh(ix): _get(INDEX, ix, ua)
    why = []; R = find_regions(bbox, json.load(open(ix, encoding='utf-8')), lambda u: size(u, ua), lambda t: (print(' ', t, flush=True), why.append(t)))
    if not R: raise OSError('no Geofabrik region contains the whole area')
    out = []; note('; '.join(why) or f'{R[0]["name"]} is enough')
    for i, p in enumerate(R): note(f'downloading {p["name"]} ({i + 1} of {len(R)})'); out.append(_pbf(p, cache, ua))
    return out

def _pbf(p, cache, ua):
    f = f'{cache}/{p["id"].replace("/", "-")}-latest.osm.pbf'
    if fresh(f): print(f'  using the cached extract {os.path.basename(f)}')
    else:
        t = time.time(); print(f'  downloading {p["name"]} from Geofabrik ...', flush=True); _get(p['urls']['pbf'], f, ua)
        print(f'  {os.path.getsize(f) / 1e6:.0f} MB in {time.time() - t:.0f} s')
    return f

def data_date(pbf):
    """when the extract's data was current (from the file header)"""
    import osmium
    h = osmium.io.Reader(pbf, osmium.osm.NOTHING).header(); return h.get('osmosis_replication_timestamp') or h.get('timestamp') or ''

def cut(pbf, bbox, out, pad=.02, meta=None):
    """everything the pipeline can ask for, in the box plus a margin -> JSON {bbox, node, way, relation}"""
    import osmium
    from osmium import osm
    s, w, n, e = bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad
    import math
    lp = WIDE / max(.2, math.cos(math.radians((s + n) / 2))); S, Wt, N, E = bbox[0] - WIDE, bbox[1] - lp, bbox[2] + WIDE, bbox[3] + lp; wide = set(WIDE_KEYS)
    rels, need = [], set()
    for r in osmium.FileProcessor(pbf, osm.RELATION).with_filter(osmium.filter.KeyFilter(*KEYS)):
        mem = [(m.type, m.ref, m.role) for m in r.members]; rels.append((r.id, dict(r.tags), mem)); need.update(m[1] for m in mem if m[0] == 'w')
    nodes, ways, extra, inbox, inwide = [], [], {}, set(), set()
    nf = osmium.filter.KeyFilter(*KEYS).enable_for(osm.NODE)
    keys = set(KEYS)
    for o in osmium.FileProcessor(pbf, osm.NODE | osm.WAY).with_locations().with_filter(nf):
        if o.is_node():
            x, y = o.location.lon, o.location.lat
            if s <= y <= n and w <= x <= e: nodes.append([o.id, x, y, dict(o.tags)])
            continue
        g = [(q.ref, q.location.lon, q.location.lat) for q in o.nodes if q.location.valid()]
        if not g: continue
        member = o.id in need
        xs = [q[1] for q in g]; ys = [q[2] for q in g]; hit = not (max(xs) < w or min(xs) > e or max(ys) < s or min(ys) > n)
        far = not hit and not (max(xs) < Wt or min(xs) > E or max(ys) < S or min(ys) > N)
        if member and (hit or far): (inbox if hit else inwide).add(o.id)
        hit = hit or (far and any(t.k in wide for t in o.tags))
        if not (member or (hit and any(t.k in keys for t in o.tags))): continue
        rec = [o.id, [q[0] for q in g], [[q[1], q[2]] for q in g], dict(o.tags)]
        if hit and any(k in keys for k in rec[3]): ways.append(rec)
        if member: extra[o.id] = rec[2]
    nid = {q[0]: (q[1], q[2]) for q in nodes}; keep = []
    for i, tags, mem in rels:
        if any((t == 'w' and (ref in inbox or (ref in inwide and wide & tags.keys()))) or (t == 'n' and ref in nid) for t, ref, _ in mem):
            keep.append([i, tags, [[t, ref, role, extra.get(ref) if t == 'w' else ([nid[ref]] if t == 'n' and ref in nid else None)] for t, ref, role in mem]])
    for l in (nodes, ways, keep): l.sort(key=lambda q: q[0])
    json.dump({'meta': dict({'data_date': data_date(pbf)}, **(meta or {})), 'spec': SPEC, 'bbox': [s, w, n, e], 'wide_bbox': [S, Wt, N, E], 'node': nodes, 'way': ways, 'relation': keep}, open(out + '.part', 'w', encoding='utf-8')); os.replace(out + '.part', out)
    print(f'  cut: {len(nodes)} points, {len(ways)} lines and shapes, {len(keep)} relations, {os.path.getsize(out) / 1e6:.1f} MB')
    return out

def carve(big, bbox, out, pad=.02):
    """one part of a big city out of the big city's own cut (a borough out of New York), read piece by piece so memory stays small. Every part of a city then shares one download and one date"""
    import gzip, ijson, math
    s, w, n, e = bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad; lp = WIDE / max(.2, math.cos(math.radians((s + n) / 2))); S, Wt, N, E = bbox[0] - WIDE, bbox[1] - lp, bbox[2] + WIDE, bbox[3] + lp; wide = set(WIDE_KEYS)
    read = lambda k: ijson.items((gzip.open if big.endswith('.gz') else open)(big, 'rb'), k, use_float=True)
    head = {k: next(read(k)) for k in ('meta', 'spec')}; B = list(read('bbox.item')); BW = list(read('wide_bbox.item'))
    if s < B[0] - 1e-6 or w < B[1] - 1e-6 or n > B[2] + 1e-6 or e > B[3] + 1e-6: raise OSError(f'{bbox} is not inside the big cut {B}')
    S, Wt, N, E = max(S, BW[0]), max(Wt, BW[1]), min(N, BW[2]), min(E, BW[3])
    def meets(cs, a, b, c, d): xs = [q[0] for q in cs]; ys = [q[1] for q in cs]; return not (max(xs) < b or min(xs) > d or max(ys) < a or min(ys) > c)
    nodes = [q for q in read('node.item') if s <= q[2] <= n and w <= q[1] <= e]; ways = []; rels = []
    for q in read('way.item'):
        if q[2] and (meets(q[2], s, w, n, e) or any(k in wide for k in q[3]) and meets(q[2], S, Wt, N, E)): ways.append(q)
    for q in read('relation.item'):
        if any(m[3] and (meets(m[3], s, w, n, e) or m[0] == 'w' and any(k in wide for k in q[1]) and meets(m[3], S, Wt, N, E)) for m in q[2]): rels.append(q)
    json.dump({'meta': head['meta'], 'spec': head['spec'], 'bbox': [s, w, n, e], 'wide_bbox': [S, Wt, N, E], 'node': nodes, 'way': ways, 'relation': rels}, open(out + '.part', 'w', encoding='utf-8')); os.replace(out + '.part', out)
    print(f'  carved: {len(nodes)} points, {len(ways)} lines and shapes, {len(rels)} relations, {os.path.getsize(out) / 1e6:.0f} MB', flush=True); return out

STMT = re.compile(r'(node|way|relation|nwr)((?:\["[^"]+"(?:[=~]"[^"]*")?\])*)\(([^)]*)\);')
COND = re.compile(r'\["([^"]+)"(?:([=~])"([^"]*)")?\]')
P = lambda c: {'lat': c[1], 'lon': c[0]}
def _bounds(cs):
    xs = [c[0] for c in cs]; ys = [c[1] for c in cs]; return {'minlat': min(ys), 'minlon': min(xs), 'maxlat': max(ys), 'maxlon': max(xs)}
def _crosses(cs, s, w, n, e):
    """does the line have a point in the box, or a segment through it?"""
    if any(s <= y <= n and w <= x <= e for x, y in cs): return True
    b = _bounds(cs)
    if b['maxlon'] < w or b['minlon'] > e or b['maxlat'] < s or b['minlat'] > n or len(cs) < 2: return False
    from shapely.geometry import LineString, box
    return LineString(cs).intersects(box(w, s, e, n))

class Extract:
    def __init__(self, f):
        self.f = f; self.light = f + '.light.json'; self.full = False
        big = os.path.getsize(f) > (30e6 if f.endswith('.gz') else 200e6)      # a big city: most of the file is building outlines, which one step needs. The others read a copy without them
        if big and os.path.exists(self.light) and os.path.getmtime(self.light) >= os.path.getmtime(f): self.d = json.load(open(self.light, encoding='utf-8'))
        else:
            self._all()
            if big:
                only = lambda t: 'building' in t and not any(k in t for k in KEYS if k != 'building')
                json.dump(dict(self.d, way=[w for w in self.d['way'] if not only(w[3])]), open(self.light + '.part', 'w', encoding='utf-8')); os.replace(self.light + '.part', self.light)
                self.d = None; self.full = False; self.d = json.load(open(self.light, encoding='utf-8'))      # and this step goes on with it too: the whole of Queens takes 6 GB
        self.meta = self.d.get('meta', {})
    def _all(self):
        import gzip
        self.d = None
        with (gzip.open if self.f.endswith('.gz') else open)(self.f, 'rt', encoding='utf-8') as h: self.d = json.load(h)
        self.full = True
    def query(self, ql):
        if not self.full and '"building"' in ql: self._all()
        m = re.fullmatch(r'\s*\[out:json\](?:\[[^\]]*\])*;(.*?)out([a-z ]*);\s*', ql, re.S)
        if not m: raise Unsupported(ql[:80])
        body = m.group(1).strip(); mode = m.group(2).split()
        if body.startswith('('): body = re.sub(r'\);\s*$', '', body[1:])
        if STMT.sub('', body).strip(): raise Unsupported(STMT.sub('', body)[:80])
        hits = {'node': {}, 'way': {}, 'relation': {}}
        for typ, conds, area in STMT.findall(body):
            if any(k == 'aeroway' for k, _, _ in COND.findall(conds)) and 'aeroway' not in self.d.get('spec', []): raise Unsupported('this cut was made before airports were kept')
            cs = [(k, (lambda v, x=x: v == x) if op == '=' else (lambda v, r=re.compile(x): r.search(v) is not None) if op == '~' else (lambda v: True)) for k, op, x in COND.findall(conds)]
            a = [float(v) for v in area.split(',')]
            if len(a) == 4:
                B = self.d['wide_bbox'] if conds and all(k in WIDE_KEYS for k, _, _ in COND.findall(conds)) and 'wide_bbox' in self.d else self.d['bbox']
                if a[0] < B[0] or a[1] < B[1] or a[2] > B[2] or a[3] > B[3]: raise Unsupported('area is larger than the cut')
            elif not (len(a) == 1 and typ == 'relation'): raise Unsupported(area)
            for t in (('node', 'way', 'relation') if typ == 'nwr' else (typ,)):
                for o in self.d[t]:
                    tags = o[1] if t == 'relation' else o[3]
                    if not all(k in tags and f(tags[k]) for k, f in cs): continue
                    if len(a) == 1:
                        if o[0] != int(a[0]): continue
                    elif t == 'node':
                        if not (a[0] <= o[2] <= a[2] and a[1] <= o[1] <= a[3]): continue
                    elif t == 'way':
                        if not _crosses(o[2], *a): continue
                    elif not any(g and _crosses(g, *a) for _, _, _, g in o[2]): continue
                    hits[t][o[0]] = o
            if len(a) == 1 and not hits['relation']: raise Unsupported(f'relation {int(a[0])} is not in the cut')
        out = []
        for i, o in sorted(hits['node'].items()): out.append({'type': 'node', 'id': i, 'lat': o[2], 'lon': o[1], 'tags': o[3]})
        for t in ('way', 'relation'):
            for i, o in sorted(hits[t].items()):
                cs = o[2] if t == 'way' else [c for q in o[2] if q[3] for c in q[3]]; el = {'type': t, 'id': i}
                b = _bounds(cs)
                if 'geom' in mode or 'bb' in mode: el['bounds'] = b
                if 'center' in mode and 'bb' not in mode: el['center'] = {'lat': round((b['minlat'] + b['maxlat']) / 2, 7), 'lon': round((b['minlon'] + b['maxlon']) / 2, 7)}
                if 'tags' not in mode:
                    if t == 'way': el['nodes'] = o[1]
                    else:
                        el['members'] = []
                        for mt, ref, role, g in o[2]:
                            q = {'type': {'n': 'node', 'w': 'way', 'r': 'relation'}[mt], 'ref': ref, 'role': role}
                            if 'geom' in mode and g: q.update({'geometry': [P(c) for c in g]} if mt == 'w' else P(g[0]))
                            el['members'].append(q)
                    if 'geom' in mode and t == 'way': el['geometry'] = [P(c) for c in cs]
                el['tags'] = o[1] if t == 'relation' else o[3]; out.append(el)
        return {'version': .6, 'generator': 'osmextract', 'osm3s': {'timestamp_osm_base': self.meta.get('data_date', '')}, 'elements': out}
