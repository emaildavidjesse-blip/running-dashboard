"""Label each run with a general route ("Green Bay Trail", "Lake Harriet", ...).

The route list below came from clustering every 2025-26 GPS track by how much of
its path overlapped with other runs. Fixed landmark rules (rather than
re-clustering on each sync) keep labels stable as new runs arrive.

Privacy: this repo is public. GPS tracks stay in ROUTE_CACHE, which is
gitignored; only the route and place names are written to runs_data.json.

Garmin gives a town but no state, so a new US destination shows as just the town
until it is added to AREAS as 'Town, ST'.

To add or change a route, edit AREAS and run:  python3 routes.py
"""
import json
import math
import os
import time

ROUTE_CACHE = 'route_cache.json'   # gitignored: activityId -> [[lat, lon], ...]
MAX_POINTS = 400
FETCH_PAUSE = 0.25
SOCCER = 'Soccer'

# Boxes are (south, north, west, east). A run belongs to the first area containing
# its start, then to the first route whose box its path enters, else to `other`.
AREAS = [
    {'place': 'North Shore', 'box': (42.060, 42.145, -87.790, -87.675),
     'routes': [
         ('Skokie Lagoons',             [(42.080, 42.145, -87.790, -87.757)]),
         ('Green Bay Trail',            [(42.0985, 42.1015, -87.7325, -87.7255)]),
         ('Winnetka Lakefront',         [(42.0960, 42.1100, -87.7225, -87.7050)]),
         ('Wilmette–Kenilworth Lakefront', [(42.0740, 42.0960, -87.7075, -87.6750)]),
         ('Indian Hill Club',           [(42.0840, 42.0965, -87.7570, -87.7360),
                                         (42.0925, 42.0965, -87.7570, -87.7270),
                                         (42.0878, 42.0915, -87.7350, -87.7275)]),
     ],
     'other': 'Neighborhood Loops'},
    {'place': 'Minneapolis, MN', 'box': (44.86, 45.05, -93.36, -93.19),
     'routes': [
         ('Lake Harriet, Minneapolis, MN', [(44.9150, 44.9300, -93.3150, -93.2985)]),
         ('Minnehaha Creek / Nokomis, Minneapolis, MN', [(44.9000, 44.9300, -93.2750, -93.2300)]),
     ],
     'other': 'Minneapolis, MN (other)'},
    {'place': 'Eagle River, WI',      'box': (45.80, 46.05, -89.35, -89.00)},
    {'place': 'Chicago, IL',          'box': (41.64, 42.019, -87.85, -87.52)},
    {'place': 'Boston, MA',           'box': (42.22, 42.40, -71.20, -70.98)},
    {'place': 'Frisco, TX',           'box': (33.07, 33.22, -96.95, -96.73)},
    {'place': 'Palo Alto, CA',        'box': (37.38, 37.47, -122.21, -122.10)},
    {'place': 'San Bruno, CA',        'box': (37.56, 37.66, -122.48, -122.38)},
    {'place': 'Bloomington, IN',      'box': (39.05, 39.25, -86.65, -86.40)},
    {'place': 'Las Vegas, NV',        'box': (36.00, 36.30, -115.35, -115.00)},
    {'place': 'Amelia Island, FL',    'box': (30.50, 30.72, -81.52, -81.40)},
    {'place': 'Ambergris Caye, Belize', 'box': (17.80, 18.15, -88.10, -87.80)},
    {'place': 'San Ignacio, Belize',  'box': (17.05, 17.25, -89.20, -88.95)},
    {'place': 'Punta Cana, DR',       'box': (18.45, 18.85, -68.75, -68.25)},
]


def _inside(p, box):
    return box[0] <= p[0] <= box[1] and box[2] <= p[1] <= box[3]


def _densify(track, step_m=40):
    """Fill gaps between GPS points so a route's box can't be stepped over."""
    out = []
    for (a, b), (c, d) in zip(track, track[1:]):
        dist = math.hypot((c - a) * 111320, (d - b) * 111320 * math.cos(math.radians(a)))
        n = max(1, int(dist / step_m)) if dist < 2000 else 1
        out += [(a + (c - a) * i / n, b + (d - b) * i / n) for i in range(n)]
    return out + [tuple(track[-1])]


def classify(track, start, town, soccer=False):
    """Return (route, place). `start` is (lat, lon) or None; `town` is Garmin's locationName."""
    start = start or (track[0] if track else None)
    area = next((a for a in AREAS if start and _inside(start, a['box'])), None)
    place = area['place'] if area else (town or 'Unknown')
    if soccer:
        return SOCCER, place
    if not area or 'routes' not in area:
        return place, place
    pts = _densify(track) if track else []
    for name, boxes in area['routes']:
        if any(_inside(p, b) for p in pts for b in boxes):
            return name, place
    return area['other'], place


# ── Sync integration ─────────────────────────────────────────────────────────

def _key(run):
    return (run['date'], run['miles'], run['title'])


def _all_runs(data):
    return [r for y, runs in (data or {}).items() if y.isdigit() for r in runs]


def _load_cache():
    try:
        with open(ROUTE_CACHE) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def _classify_entry(e, soccer):
    return classify(e['track'], e['start'], e['town'], soccer)


class Router:
    """Labels runs during a sync, downloading a GPS track only for runs not seen before."""

    def __init__(self, previous, fetch):
        self.fetch = fetch                      # activityId -> Garmin activity-details dict
        self.cache = _load_cache()
        self.prior = {_key(r): (r['route'], r.get('place'))
                      for r in _all_runs(previous) if r.get('route')}
        self.fetched = self.failed = 0

    def label(self, act, run):
        """Set run['route'] and run['place']. Never raises: a failed fetch leaves route None."""
        aid = str(act.get('activityId'))
        lat, lon = act.get('startLatitude'), act.get('startLongitude')
        start = [lat, lon] if lat is not None and lon is not None else None
        town = act.get('locationName')
        if run['soccer']:
            run['route'], run['place'] = classify([], start, town, True)
        elif aid in self.cache:
            run['route'], run['place'] = _classify_entry(self.cache[aid], False)
        elif _key(run) in self.prior:
            run['route'], run['place'] = self.prior[_key(run)]
        elif start is None:
            run['route'], run['place'] = 'No GPS', None
        else:
            track = self._fetch_track(aid)
            if track is None:
                run['route'], run['place'] = None, None
                return
            self.cache[aid] = {'key': list(_key(run)), 'start': start, 'town': town, 'track': track}
            run['route'], run['place'] = classify(track, start, town)

    def _fetch_track(self, aid):
        if self.failed >= 3:      # Garmin is unhappy: stop asking, retry on the next sync
            return None
        try:
            if self.fetched:
                time.sleep(FETCH_PAUSE)
            self.fetched += 1
            poly = (self.fetch(aid).get('geoPolylineDTO') or {}).get('polyline') or []
            track = [[round(p['lat'], 5), round(p['lon'], 5)] for p in poly
                     if p.get('lat') is not None and p.get('lon') is not None]
            if track:
                return track
            print(f'  WARNING: empty GPS track for activity {aid} — route left blank')
        except Exception as e:
            print(f'  WARNING: GPS track for activity {aid} failed: {e}')
        self.failed += 1
        return None

    def save(self):
        if self.fetched > self.failed:
            tmp = ROUTE_CACHE + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(self.cache, f)
            os.replace(tmp, ROUTE_CACHE)
        print(f'  routes: {self.fetched} GPS tracks downloaded, {self.failed} failed')


def relabel(data_file='runs_data.json'):
    """Re-apply AREAS to every stored run using cached tracks (no network)."""
    with open(data_file) as f:
        data = json.load(f)
    by_key = {tuple(e['key']): e for e in _load_cache().values()}
    changed = missing = 0
    for r in _all_runs(data):
        e = by_key.get(_key(r))
        if e is None:
            missing += 1
            continue
        new = _classify_entry(e, r['soccer'])
        changed += new != (r.get('route'), r.get('place'))
        r['route'], r['place'] = new
    tmp = data_file + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, data_file)
    print(f'{changed} runs relabeled, {missing} without a cached track (left as they were)')


if __name__ == '__main__':
    relabel()
