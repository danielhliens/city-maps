"""osmextract.py: answer the pipeline's Overpass queries from a local OpenStreetMap extract (.osm.pbf), no Overpass needed.
  find_region(bbox)          smallest Geofabrik region whose shape contains the box (download.geofabrik.de/index-v1.json)
  get_pbf(bbox, cache)       downloads that region once; a cached file younger than a week is reused
  cut(pbf, bbox, out)        cuts the box out of the extract into one small JSON file
  Extract(out).query(ql)     same JSON as Overpass for the query shapes the pipeline uses:
                             node|way|relation|nwr ["k"="v"] ["k"~"regex"] ["k"] (s,w,n,e) or relation(ID);  out | out geom | out center [bb] [tags]
An unsupported query raises Unsupported, and the caller falls back to Overpass.
Needs: pip install osmium shapely"""
import json, os, re, sys, time, urllib.request
MAX_AGE = 7 * 86400
INDEX = 'https://download.geofabrik.de/index-v1.json'
KEYS = ('highway', 'waterway', 'natural', 'leisure', 'shop', 'amenity', 'boundary', 'place', 'building', 'railway', 'landuse')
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

def get_pbf(bbox, cache, ua):
    os.makedirs(cache, exist_ok=True); ix = f'{cache}/geofabrik_index.json'
    if not fresh(ix): _get(INDEX, ix, ua)
    p = find_region(bbox, json.load(open(ix, encoding='utf-8')))
    if not p: raise OSError('no Geofabrik region contains the whole area')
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
        import gzip
        with (gzip.open if f.endswith('.gz') else open)(f, 'rt', encoding='utf-8') as h: self.d = json.load(h)
        self.meta = self.d.get('meta', {})
    def query(self, ql):
        m = re.fullmatch(r'\s*\[out:json\](?:\[[^\]]*\])*;(.*?)out([a-z ]*);\s*', ql, re.S)
        if not m: raise Unsupported(ql[:80])
        body = m.group(1).strip(); mode = m.group(2).split()
        if body.startswith('('): body = re.sub(r'\);\s*$', '', body[1:])
        if STMT.sub('', body).strip(): raise Unsupported(STMT.sub('', body)[:80])
        hits = {'node': {}, 'way': {}, 'relation': {}}
        for typ, conds, area in STMT.findall(body):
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
