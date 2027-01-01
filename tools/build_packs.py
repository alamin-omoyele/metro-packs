#!/usr/bin/env python3
"""Builds "city packs" from OpenStreetMap country extracts (download.geofabrik.de).

    python3 tools/build_packs.py --cities Lagos Abuja London

A pack is a zip the game downloads ready-made:
    core.json        lines, sea and water, airports, landmarks
    tiles/X_Y.json   main roads, parks, land use    (seen zoomed out)
    near/X_Y.json    every street and building      (seen close up)
Needs: pip install osmium shapely, and the osmium-tool program for large extracts.
Map data (c) OpenStreetMap contributors, ODbL.
"""
import argparse, datetime, json, math, os, re, shutil, subprocess, sys, time, unicodedata, urllib.request, zipfile

import osmium
from shapely.geometry import LineString, Point, Polygon, box as rectangle, shape
from shapely.ops import polygonize, unary_union

from relief import relief

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TILE, NEAR = 0.05, 0.02          # degrees; must match scripts/tiles.gd
INDEX_URL = "https://download.geofabrik.de/index-v1.json"
PALETTE = ["#3ea0ff", "#ff5c6c", "#4cd97b", "#ffb347", "#c38bff", "#2fd6d0", "#ff7ac8", "#e6e65a"]
MODES = {"subway": "metro", "light_rail": "metro", "tram": "tram", "train": "train"}
MAIN = {"motorway", "trunk", "primary", "secondary", "tertiary"}
STREET = {"residential", "unclassified", "living_street", "pedestrian", "service"}
BUILDING_REACH = 0.0055          # about 600 m from a station
MOST_BUILDINGS = 1400            # per near tile, biggest first


def slug(name):
    """Same rule as Game.slug in the game."""
    return name.lower().replace(" ", "_").replace(".", "").replace(",", "")


def file_name(city):
    plain = re.sub(r"[^a-z0-9]+", "_", slug(city["name"]).encode("ascii", "ignore").decode())
    return plain.strip("_") + ".zip"


def gap(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def rounded(coords):
    return [[round(x, 5), round(y, 5)] for x, y in coords]


def thin(path, tolerance=0.00005):
    if len(path) < 3:
        return rounded(path)
    return rounded(LineString(path).simplify(tolerance, preserve_topology=False).coords)


def ring_of(coords, tolerance=0.00005):
    if len(coords) < 4:
        return None
    simple = Polygon(coords).simplify(tolerance)
    if simple.is_empty or simple.geom_type != "Polygon":
        return None
    out = rounded(simple.exterior.coords)[:-1]
    return out if len(out) > 2 else None


# ------------------------------------------------------------ getting the data

# The map server is sometimes unreachable for a few minutes, so wait it out.
DOWNLOAD_TRIES = 8


def download(url, path):
    print("   downloading %s" % url, flush=True)
    request = urllib.request.Request(url, headers={"User-Agent": "MetroWorldPacks/2.0"})
    for attempt in range(DOWNLOAD_TRIES):
        try:
            with urllib.request.urlopen(request, timeout=600) as reply, open(path + ".part", "wb") as out:
                shutil.copyfileobj(reply, out, 1 << 20)
            os.replace(path + ".part", path)
            return path
        except OSError as error:
            if attempt == DOWNLOAD_TRIES - 1:
                raise
            print("      retrying (%s)" % error, flush=True)
            time.sleep(min(30 * (attempt + 1), 120))


# Places around the middle of a city, used to find neighbouring map extracts.
AROUND = [(dx, dy) for dx in (0.0, -0.3, 0.3, -0.65, 0.65) for dy in (0.0, -0.18, 0.18, -0.38, 0.38)]


def extracts_for(city, index):
    """The Geofabrik extracts needed to cover a city, its own first.

    A city near a border needs its neighbour's too (New York without New
    Jersey shows New Jersey as sea). Only extracts that aren't split further
    are added as neighbours, so a point out at sea never drags in a continent."""
    features = [f for f in index["features"]
                if f["properties"].get("urls", {}).get("pbf") and f.get("geometry")]
    split_further = {f["properties"].get("parent") for f in features}
    outlines = [(shape(f["geometry"]), f["properties"]) for f in features]
    outlines.sort(key=lambda o: o[0].area)
    chosen = []  # (outline, url)
    for dx, dy in AROUND:
        here = Point(city["lon"] + dx, city["lat"] + dy)
        middle = dx == 0 and dy == 0
        if any(outline.contains(here) for outline, _ in chosen):
            continue
        for outline, properties in outlines:
            if outline.contains(here):
                if middle or properties.get("id") not in split_further:
                    chosen.append((outline, properties["urls"]["pbf"]))
                break
        if middle and not chosen:
            raise RuntimeError("no map extract covers this city")
    return [url for _, url in chosen]


def cut(sources, city, work):
    """A much smaller file holding only the city and its surroundings."""
    if not shutil.which("osmium"):
        return sources[0]
    area = "%f,%f,%f,%f" % (city["lon"] - 0.75, city["lat"] - 0.45, city["lon"] + 0.75, city["lat"] + 0.45)
    parts = []
    for number, source in enumerate(sources):
        parts.append(os.path.join(work, "part%d.osm.pbf" % number))
        subprocess.run(["osmium", "extract", "--overwrite", "-s", "smart", "-b", area, source, "-o", parts[-1]],
                       check=True)
    target = os.path.join(work, "cut.osm.pbf")
    if len(parts) == 1:
        os.replace(parts[0], target)
    else:
        subprocess.run(["osmium", "merge", "--overwrite", *parts, "-o", target], check=True)
    return target


# ------------------------------------------------------------ lines

def read_routes(source):
    routes = []
    for rel in osmium.FileProcessor(source, osmium.osm.RELATION):
        if rel.tags.get("type") != "route" or rel.tags.get("route") not in MODES:
            continue
        if rel.tags.get("route") == "train" and rel.tags.get("service") in ("long_distance", "high_speed", "night"):
            continue
        routes.append((dict((t.k, t.v) for t in rel.tags),
                       [(m.type, m.ref, m.role) for m in rel.members]))
    return routes


def chain(pieces):
    """Joins way pieces, in order, into one path, flipping them where needed."""
    path = []
    for i, original in enumerate(pieces):
        piece = list(original)
        if not path:
            if i + 1 < len(pieces) and piece[0] in (pieces[i + 1][0], pieces[i + 1][-1]):
                piece.reverse()
            path += piece
            continue
        if gap(path[-1], piece[-1]) < gap(path[-1], piece[0]):
            piece.reverse()
        if path[-1] == piece[0]:
            piece = piece[1:]
        path += piece
    return path


def station_name(name):
    """"Bank Platform 5" and "Bank" are the same station."""
    return re.sub(r"\s*[\(\[]?\b(platforms?|bay)\s*[0-9a-z&/ -]{0,6}[\)\]]?$", "", name, flags=re.I).strip() or name


def build_lines(routes, stops_at, ways):
    found = []
    for tags, members in routes:
        stops, pieces = [], []
        for kind, ref, role in members:
            if kind == "n" and role.startswith("stop") and ref in stops_at:
                name, at = stops_at[ref]
                name = station_name(name)
                if name and (not stops or stops[-1][0] != name):
                    stops.append([name, at])
            elif kind == "w" and not role.startswith("platform") and ref in ways:
                pieces.append(ways[ref])
        if len(stops) > 1 and pieces:
            found.append((tags, stops, pieces))
    return tidy_lines(found)


ARROW = "(?:\u2192|\u2194|\u21d2|\u21c4|\u27f6|<=>|<->|->|=>)"


def latin(text):
    return all(unicodedata.name(c, "").startswith("LATIN") for c in text if c.isalpha())


def short_name(ref, mode):
    """A label made from the line's number or letter alone."""
    if "line" in ref.lower() or (mode == "metro" and re.match(r"[^\W\d_]{1,2}\d", ref)):
        return ref
    return "%s %s" % ({"tram": "Tram", "train": "Train"}.get(mode, "Line"), ref)


SERVICE = r"\s*\([^()]*\b(?:nights?|weekends?|evenings?|rush|peak|weekdays?|days)\b[^()]*\)"


def line_ref(tags):
    return str(tags.get("ref", "")).strip().strip("<>")


def line_label(tags, mode):
    """A short name for a line, readable in English wherever the map allows."""
    ref = line_ref(tags)
    name = tags.get("name:en") or tags.get("name", "")
    name = re.sub(r"<(\w+)>", r"\1", re.sub(SERVICE, "", name, flags=re.I))  # "<F> Train"
    name = re.sub(r"^NYCS - ", "", name)
    name = re.sub(r"\([^()]*%s[^()]*\)" % ARROW, "", name)  # "Line 2 (A -> B)"
    name = re.split("[:\uff1a]", name)[0].strip()
    if name and not latin(name):  # "\u8f15\u9435610\u7dab Light Rail 610": keep the Latin words
        words = " ".join(w for w in name.split() if latin(w))
        name = words if sum(c.isalpha() for c in words) >= 4 else name
    if re.search(ARROW, name):  # only the two ends are named
        if ref and latin(ref):
            return short_name(ref, mode)
        name = " - ".join(sorted(p.strip() for p in re.split(ARROW, name) if p.strip()))
    if name and latin(name):
        return name
    if ref and latin(ref):
        return short_name(ref, mode)
    return name or ref or "Line"


def tidy_lines(found):
    """One entry per real line: drops the return direction and short variants."""
    found.sort(key=lambda r: -len(r[1]))
    result, kept, everywhere = [], [], {}
    for tags, stops, pieces in found:
        mode = MODES[tags.get("route", "subway")]
        label = line_label(tags, mode)
        ref = line_ref(tags)
        names = {s[0] for s in stops}
        ridden = everywhere.setdefault(mode, set())
        same = []
        for line in kept:
            if line["mode"] != mode:
                continue
            both = len(names & line["names"])
            if ref and line["ref"]:
                if ref == line["ref"] and both:
                    same.append(line)
            elif line["label"] == label or both >= 0.9 * len(names | line["names"]):
                same.append(line)
        if mode == "train":
            # Timetables map dozens of services over the same rails.
            if len(names - ridden) < max(2, 0.3 * len(names)):
                continue
        elif same and len(names.difference(*[l["names"] for l in same])) < max(3, 0.2 * len(names)):
            for line in same:
                line["names"] |= names
            continue
        ridden |= names
        taken = {l["label"] for l in kept}
        shown = label if label not in taken else "%s (to %s)" % (label, stops[-1][0])
        colour = tags.get("colour", PALETTE[len(taken) % len(PALETTE)])
        kept.append({"mode": mode, "ref": ref, "label": label, "names": set(names)})
        result.append({"name": shown, "mode": mode, "color": colour,
                       "track": rounded(chain(pieces)), "stations": stops})
    return result


def untangle(path, near=0.0002, reach=0.03):
    """Cuts places where joined-up map pieces run on, double back and return.
    Same rule as scripts/geo.gd, done here so the game needn't."""
    def closest(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = dx * dx + dy * dy
        t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length)) if length else 0.0
        return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)

    def back_on_itself(a, b, c):
        ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], c[0] - b[0], c[1] - b[1]
        size = math.hypot(ux, uy) * math.hypot(vx, vy)
        return size > 0 and (ux * vx + uy * vy) / size < -0.2

    out = list(path)
    i = 0
    while i < len(out) - 2:
        travelled, turned, back = 0.0, False, -1
        for j in range(i + 1, len(out)):
            a, b = out[j - 1], out[j]
            travelled += gap(a, b)
            if travelled > reach:
                break
            if j >= i + 2 and back_on_itself(out[j - 2], a, b):
                turned = True
            if turned and travelled > near * 4 and closest(out[i], a, b) < near:
                back = j
        if back > i + 1:
            del out[i + 1:back]
        i += 1
    i = 1
    while i < len(out) - 1:
        if back_on_itself(out[i - 1], out[i], out[i + 1]) \
                and min(gap(out[i - 1], out[i]), gap(out[i], out[i + 1])) < near * 2:
            del out[i]
            i = max(1, i - 1)
        else:
            i += 1
    return out


def thin_out_trains(lines):
    """National rail maps dozens of services over the same rails. Judged by the
    stations left inside the city, keep only those that reach somewhere new."""
    covered, kept = set(), [l for l in lines if l["mode"] != "train"]
    for line in kept:
        covered |= {s[0] for s in line["stations"]}
    trains = sorted((l for l in lines if l["mode"] == "train"), key=lambda l: -len(l["stations"]))
    per_name = {}
    for line in trains:
        key = line["name"].split(" (to ")[0]
        if per_name.get(key, 0) >= 2:
            continue
        names = {s[0] for s in line["stations"]}
        fresh = len(names - covered)
        if fresh >= 3 and fresh >= 0.4 * len(names):
            covered |= names
            per_name[key] = per_name.get(key, 0) + 1
            kept.append(line)
    if trains and not any(l["mode"] == "train" for l in kept):
        kept.append(trains[0])  # a city with one short rail line keeps it
    return kept


def inside(p, b):
    s, w, n, e = b
    return s <= p[1] <= n and w <= p[0] <= e


def clip_line(line, b):
    """Cuts a long-distance line down to the city. Returns (line, exits)."""
    runs, run = [], []
    for p in line["track"]:
        if inside(p, b):
            run.append(p)
        elif run:
            runs.append(run)
            run = []
    if run:
        runs.append(run)
    if not runs:
        return None, []
    track = max(runs, key=len)
    near = lambda path, p: min(range(len(path)), key=lambda i: gap(path[i], p))
    stations = [s for s in line["stations"] if inside(s[1], b) and gap(track[near(track, s[1])], s[1]) < 0.01]
    if len(track) < 2 or len(stations) < 2:
        return None, []
    exits = []
    full = line["track"]
    for terminus in (line["stations"][0], line["stations"][-1]):
        if not inside(terminus[1], b):
            there = near(full, terminus[1])
            end = min([track[0], track[-1]], key=lambda p: abs(full.index(p) - there))
            exits.append([terminus[0], end, line["name"]])
    return dict(line, track=track, stations=stations), exits


def map_box(city, lines):
    """The area to map: the lines plus a margin, widened to a landscape screen."""
    local = [p for l in lines if l["mode"] != "train" for p in l["track"]]
    if not local:
        local = [[city["lon"] - 0.12, city["lat"] - 0.08], [city["lon"] + 0.12, city["lat"] + 0.08]]
    lons, lats = [p[0] for p in local], [p[1] for p in local]
    s, w, n, e = min(lats) - 0.035, min(lons) - 0.035, max(lats) + 0.035, max(lons) + 0.035
    shrink = math.cos(math.radians(city["lat"]))
    wide, tall = (e - w) * shrink, n - s
    if wide < tall * 1.6:
        extra = (tall * 1.6 - wide) / shrink / 2
        w, e = w - extra, e + extra
    elif wide > tall * 2.0:
        extra = (wide / 2.0 - tall) / 2
        s, n = s - extra, n + extra
    return (s, w, n, e)


# ------------------------------------------------------------ the sea

def sea_polygons(coasts, b):
    """Coastlines are lines with the water on their right. Cut the box into faces
    along them and keep the faces the water side points into."""
    s, w, n, e = b
    area = rectangle(w, s, e, n)
    lines = [LineString(c) for c in coasts if len(c) > 1]
    lines = [l for l in lines if l.intersects(area)]
    if not lines:
        return []
    faces = list(polygonize(unary_union([area.exterior] + [l.intersection(area) for l in lines])))
    votes = [0] * len(faces)
    for coast in coasts:
        for (ax, ay), (bx, by) in zip(coast, coast[1:]):
            length = math.hypot(bx - ax, by - ay)
            mx, my = (ax + bx) / 2, (ay + by) / 2
            if length == 0 or not (w < mx < e and s < my < n):
                continue
            step = 0.00002
            for side, value in ((1, 1), (-1, -1)):  # right of travel is water
                p = Point(mx + side * (by - ay) / length * step, my - side * (bx - ax) / length * step)
                for i, face in enumerate(faces):
                    if face.bounds[0] <= p.x <= face.bounds[2] and face.bounds[1] <= p.y <= face.bounds[3] \
                            and face.contains(p):
                        votes[i] += value
                        break
    out = []
    for face, vote in zip(faces, votes):
        if vote > 0:
            face = face.simplify(0.00005)
            out.append([rounded(face.exterior.coords)[:-1]] +
                       [rounded(hole.coords)[:-1] for hole in face.interiors])
    return out


def gridded(body, box=None, step=0.02):
    """Cuts one stretch of water into small, simple pieces. A coast with thousands
    of points is slow to draw and test against, and the game cannot fill it if
    it crosses itself anywhere."""
    shape = Polygon(body[0], body[1:])
    if not shape.is_valid:
        shape = shape.buffer(0)
    if box:  # a long river or a big lake can run far beyond the map
        shape = shape.intersection(rectangle(box[1], box[0], box[3], box[2]))
    if shape.is_empty:
        return []
    west, south, east, north = shape.bounds
    out = []

    def keep(part):
        if part.geom_type != "Polygon":
            for inner in getattr(part, "geoms", []):
                keep(inner)
        elif part.area > 2e-9:
            ring = lambda r: rounded(r.coords)[:-1]
            piece = [ring(part.exterior)] + [ring(h) for h in part.interiors if len(h.coords) > 3]
            if len(piece[0]) > 2:
                out.append(piece)

    for x in range(math.floor(west / step), math.floor(east / step) + 1):
        for y in range(math.floor(south / step), math.floor(north / step) + 1):
            keep(shape.intersection(rectangle(x * step, y * step, (x + 1) * step, (y + 1) * step)))
    return out


# ------------------------------------------------------------ reading the map

LATIN_NAMES = tuple("name:%s" % k for k in (
    "ja_rm", "ja-Latn", "ko-Latn", "ko_rm", "zh_pinyin", "zh-Latn", "ru-Latn", "uk-Latn", "be-Latn",
    "ar-Latn", "fa-Latn", "el-Latn"))


def title_of(tags):
    english = tags.get("name:en") or tags.get("int_name") or tags.get("name:latin")
    if not english:  # e.g. name:ru-Latn, name:ja_rm
        english = next((tags.get(k) for k in LATIN_NAMES if tags.get(k)), None)
    return english or tags.get("name") or ""


def landmark_kind(tags):
    if tags.get("leisure") == "stadium":
        return "stadium"
    if tags.get("tourism") == "museum":
        return "museum"
    if tags.get("amenity") == "university":
        return "university"
    if "wikidata" in tags and (tags.get("tourism") == "attraction" or tags.get("historic") == "monument"):
        return "sight"
    return ""


class Map:
    """Everything the pack needs, gathered in one pass over the file."""

    def __init__(self, source, route_ways, stop_nodes, close):
        self.close = close          # only buildings near a station are kept
        self.ways, self.stops = {}, {}
        self.roads, self.coasts, self.water, self.green, self.land = [], [], [], [], []
        self.buildings, self.airports, self.terminals, self.runways = [], [], [], []
        self.marks, self.tunnels = [], []
        processor = osmium.FileProcessor(source).with_locations().with_areas() \
            .with_filter(osmium.filter.EmptyTagFilter())
        for item in processor:
            if item.is_node():
                if item.id in stop_nodes:
                    self.stops[item.id] = (title_of(item.tags), [round(item.lon, 5), round(item.lat, 5)])
                if item.tags and landmark_kind(item.tags) and title_of(item.tags):
                    self.marks.append((title_of(item.tags), [item.lon, item.lat], landmark_kind(item.tags)))
            elif item.is_way():
                self.way(item, route_ways)
            elif item.is_area():
                self.area(item)

    def way(self, item, route_ways):
        tags = item.tags
        kind = tags.get("highway", "")
        wanted = item.id in route_ways
        coast = tags.get("natural") == "coastline"
        runway = tags.get("aeroway") == "runway"
        kind = kind[:-5] if kind.endswith("_link") else kind
        if not (wanted or coast or runway or kind in MAIN or kind in STREET):
            return
        try:
            path = [(n.location.lon, n.location.lat) for n in item.nodes]
        except osmium.InvalidLocationError:
            return
        if len(path) < 2:
            return
        if wanted:
            self.ways[item.id] = [list(p) for p in path]
            if tags.get("tunnel", "no") != "no":
                self.tunnels.append(("tunnel", thin(path)))
        if coast:
            self.coasts.append(path)
        elif runway:
            self.runways.append(thin(path))
        elif kind in MAIN or (kind in STREET and tags.get("service") not in ("parking_aisle", "driveway")):
            self.roads.append((kind, path, title_of(tags) if kind in MAIN else ""))

    def area(self, item):
        tags = item.tags
        building = "building" in tags
        natural, leisure = tags.get("natural"), tags.get("leisure")
        use, aero = tags.get("landuse"), tags.get("aeroway")
        water = natural == "water" or tags.get("waterway") == "riverbank" or use in ("reservoir", "basin")
        green = leisure in ("park", "garden", "golf_course", "pitch", "nature_reserve", "cemetery") \
            or natural in ("wood", "beach", "wetland", "scrub") \
            or use in ("forest", "grass", "recreation_ground", "meadow", "cemetery", "farmland")
        plot = {"residential": "residential", "commercial": "commercial", "retail": "commercial",
                "industrial": "industrial", "railway": "industrial"}.get(use)
        mark = landmark_kind(tags)
        if building and not mark and aero != "terminal":
            # A big city has millions of buildings; drop the far ones straight away.
            for ring in item.outer_rings():
                first = next(iter(ring))
                if (int(first.lon // BUILDING_REACH), int(first.lat // BUILDING_REACH)) not in self.close:
                    return
                break
        if not (building or water or green or plot or mark or aero in ("aerodrome", "terminal")):
            return
        try:
            outlines = []
            for outer in item.outer_rings():
                out = [(n.location.lon, n.location.lat) for n in outer]
                holes = [[(n.location.lon, n.location.lat) for n in inner] for inner in item.inner_rings(outer)]
                outlines.append((out, holes))
        except osmium.InvalidLocationError:
            return
        for out, holes in outlines:
            if len(out) < 4:
                continue
            if mark and title_of(tags):
                middle = Polygon(out).centroid
                self.marks.append((title_of(tags), [middle.x, middle.y], mark))
                mark = ""
            if aero == "terminal":
                ring = ring_of(out)
                if ring:
                    self.terminals.append(ring)
            elif building:
                self.buildings.append((tags.get("building:levels", ""), out))
            elif water:
                ring = ring_of(out)
                if ring:
                    self.water.append([ring] + [r for r in (ring_of(h) for h in holes) if r])
            elif aero == "aerodrome" and (tags.get("iata") or "international" in title_of(tags).lower()):
                ring = ring_of(out, 0.0001)
                if ring:
                    self.airports.append([title_of(tags), ring])
            elif green:
                ring = ring_of(out, 0.0001)
                if ring:
                    self.green.append(ring)
            elif plot:
                ring = ring_of(out, 0.0001)
                if ring:
                    self.land.append([plot, ring])


# ------------------------------------------------------------ cutting into tiles

def key_of(p, size):
    return "%d_%d" % (math.floor(p[0] / size), math.floor(p[1] / size))


def split(path, size):
    """A line cut where it crosses from one tile into the next. Long straight
    stretches get extra points first, and neighbouring parts overlap by one, so
    every tile knows about every road that enters it."""
    dense = path[:1]
    for (ax, ay), (bx, by) in zip(path, path[1:]):
        steps = max(1, math.ceil(math.hypot(bx - ax, by - ay) / (size / 8)))
        dense += [[round(ax + (bx - ax) * k / steps, 5), round(ay + (by - ay) * k / steps, 5)]
                  for k in range(1, steps + 1)]
    start = 0
    for i in range(1, len(dense)):
        if key_of(dense[i], size) != key_of(dense[start], size):
            yield key_of(dense[start], size), dense[max(start - 1, 0):i + 1]
            start = i
    if len(dense) - start > 1:
        yield key_of(dense[start], size), dense[max(start - 1, 0):]


def middle_of(ring):
    return [sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring)]


def cells_near(points):
    """Grid squares within reach of any of these places."""
    step = BUILDING_REACH
    return {(int(p[0] // step) + i, int(p[1] // step) + j) for p in points for i in (-1, 0, 1) for j in (-1, 0, 1)}


def make_tiles(found, lines, b):
    s, w, n, e = b
    far, near = {}, {}
    tile = lambda key: far.setdefault(key, {"roads": [], "green": [], "land": []})
    fine = lambda key: near.setdefault(key, {"roads": [], "buildings": []})
    for kind, path, name in found.roads:
        if not any(w <= x <= e and s <= y <= n for x, y in path):
            continue
        simple = thin(path, 0.00004)
        if kind in MAIN:
            for key, part in split(thin(path, 0.00012), TILE):
                tile(key)["roads"].append([kind, part])
        for key, part in split(simple, NEAR):
            fine(key)["roads"].append([kind, part, name])
    for ring in found.green:
        if inside(middle_of(ring), b):
            tile(key_of(middle_of(ring), TILE))["green"].append(ring)
    for kind, ring in found.land:
        if inside(middle_of(ring), b):
            tile(key_of(middle_of(ring), TILE))["land"].append([kind, ring])

    # Real building shapes near the stations; the game fills in the rest.
    step = BUILDING_REACH
    close = cells_near([p for line in lines for _, p in line["stations"]])
    sized = {}
    for levels, out in found.buildings:
        x, y = out[0]
        if (int(x // step), int(y // step)) not in close:
            continue
        ring = ring_of(out, 0.00003)
        if not ring:
            continue
        xs, ys = [p[0] for p in ring], [p[1] for p in ring]
        size = (max(xs) - min(xs)) * (max(ys) - min(ys))
        try:
            height = max(1, min(60, int(float(levels))))
        except ValueError:
            height = 2
        sized.setdefault(key_of(ring[0], NEAR), []).append((size, height, ring))
    for key, list_ in sized.items():
        list_.sort(key=lambda item: -item[0])
        fine(key)["buildings"] = [[h, ring] for _, h, ring in list_[:MOST_BUILDINGS]]
    return far, near


def pick_landmarks(marks, lines, built_in):
    stops = [s[1] for l in lines for s in l["stations"]]
    out = [[m[0], m[1], m[2] if len(m) > 2 else "sight"] for m in built_in]
    names = {m[0] for m in out}
    ranked = []
    order = {"sight": 0, "stadium": 0, "museum": 1, "university": 2}
    for name, at, kind in marks:
        if name not in names:
            names.add(name)
            near = min(gap(p, at) for p in stops)
            if near < 0.012:
                ranked.append((order[kind], near, name, at, kind))
    ranked.sort()
    out += [[name, [round(at[0], 5), round(at[1], 5)], kind] for _, _, name, at, kind in ranked]
    return out[:24]


# ------------------------------------------------------------ one city

def build_city(city, source, work):
    name = city["name"]
    small = cut([source] if isinstance(source, str) else source, city, work)
    print("   reading lines", flush=True)
    routes = read_routes(small)
    route_ways = {ref for _, members in routes for kind, ref, _ in members if kind == "w"}
    stop_nodes = {ref for _, members in routes for kind, ref, role in members
                  if kind == "n" and role.startswith("stop")}
    where = [[n.lon, n.lat] for n in osmium.FileProcessor(small, osmium.osm.NODE) if n.id in stop_nodes]
    built = os.path.join(ROOT, "data", "cities", slug(name) + ".json")
    if os.path.exists(built):
        with open(built, encoding="utf-8") as f:
            where += [p for l in json.load(f)["lines"] for _, p in l["stations"]]
    print("   reading the map", flush=True)
    found = Map(small, route_ways, stop_nodes, cells_near(where))
    lines = build_lines(routes, found.stops, found.ways)

    # A city that ships with the game keeps its hand-checked lines, so saves still match.
    built_in = os.path.join(ROOT, "data", "cities", slug(name) + ".json")
    base = {}
    if os.path.exists(built_in):
        with open(built_in, encoding="utf-8") as f:
            base = json.load(f)
        for line in base["lines"]:
            line.setdefault("mode", "metro")
        lines = base["lines"] + [l for l in lines if l["mode"] == "tram" or l["mode"] == "train"]

    # Only lines that are really in this city.
    around = (city["lat"] - 0.3, city["lon"] - 0.45, city["lat"] + 0.3, city["lon"] + 0.45)
    lines = [l for l in lines if any(inside(s[1], around) for s in l["stations"])]
    if not lines:
        raise RuntimeError("no metro, tram or train lines are mapped here")
    b = map_box(city, lines)
    kept, exits = [], []
    for line in lines:
        if not all(inside(p, b) for p in line["track"]):
            line, ways_out = clip_line(line, b)
            exits += ways_out
        if line:
            kept.append(line)
    kept = thin_out_trains(kept)
    if not kept:
        raise RuntimeError("no line has two stations inside the city")

    for line in kept:
        line["track"] = untangle(line["track"])
    used = set()  # the save file tells lines apart by name
    for line in kept:
        name_, n = line["name"], 2
        while line["name"] in used:
            line["name"], n = "%s %d" % (name_, n), n + 1
        used.add(line["name"])

    print("   sea, streets and buildings", flush=True)
    far, near = make_tiles(found, kept, b)
    area = rectangle(b[1], b[0], b[3], b[2])
    touches = lambda ring: area.intersects(Polygon(ring))
    core = {
        "format": 2, "city": name, "lat": city["lat"], "lon": city["lon"],
        "modes": sorted({l["mode"] for l in kept}), "lines": kept, "exits": exits, "box": list(b),
        "water": [piece for body in sea_polygons(found.coasts, b)
                  + [body for body in found.water if touches(body[0])] for piece in gridded(body, b)],
        "shores": [], "airports": [a for a in found.airports if touches(a[1])],
        "terminals": [t for t in found.terminals if touches(t)], "runways": found.runways,
        "sections": [list(t) for t in found.tunnels if any(inside(p, b) for p in t[1])],
        "landmarks": pick_landmarks(found.marks, kept, base.get("landmarks", [])),
        "buildings": base.get("buildings", []), "tiles": sorted(far), "near": sorted(near)}
    return core, far, near


def write_pack(path, core, far, near, hills=None):
    part = path + ".part"
    compact = lambda value: json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as pack:
        pack.writestr("core.json", compact(core))
        if hills:
            pack.writestr("relief.png", hills)
        for folder, tiles in (("tiles", far), ("near", near)):
            for key, value in tiles.items():
                pack.writestr("%s/%s.json" % (folder, key), compact(value))
    os.replace(part, path)


# ------------------------------------------------------------ the whole run

def shard_of(wanted, part, parts):
    """One machine's share. A country's cities stay together, so its map is
    downloaded once; the biggest countries are dealt out first to even things up."""
    countries = {}
    for city in wanted:
        countries.setdefault(city["country"], []).append(city)
    loads = [[] for _ in range(parts)]
    for name in sorted(countries, key=lambda n: (-len(countries[n]), n)):
        min(loads, key=len).extend(countries[name])
    return loads[part]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--cities", nargs="*", default=[])
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--existing", action="store_true", help="rebuild what is already published")
    parser.add_argument("--out", default=os.path.join(ROOT, "packs"))
    parser.add_argument("--minutes", type=int, default=0, help="stop starting new cities after this long")
    parser.add_argument("--shard", help="K/N: build only the Kth of N shares (from 0)")
    parser.add_argument("--source", help="use this .osm / .pbf file instead of downloading")
    args = parser.parse_args(argv)

    with open(os.path.join(ROOT, "data", "cities.json"), encoding="utf-8") as f:
        catalogue = json.load(f)
    by_name = {slug(c["name"]): c for c in catalogue}
    os.makedirs(args.out, exist_ok=True)
    index_path = os.path.join(args.out, "index.json")
    index = {}
    if os.path.exists(index_path):
        with open(index_path, encoding="utf-8") as f:
            index = {c["name"]: c for c in json.load(f)["cities"]}

    if args.all:
        wanted = sorted(catalogue, key=lambda c: index.get(c["name"], {}).get("built", ""))
    else:
        names = args.cities + (list(index) if args.existing else [])
        unknown = [n for n in names if slug(n) not in by_name]
        if unknown or not names:
            parser.error("unknown or missing city: %s" % ", ".join(unknown or ["use --cities or --all"]))
        wanted = [by_name[slug(n)] for n in dict.fromkeys(names)]

    if args.shard:
        part, parts = map(int, args.shard.split("/"))
        wanted = shard_of(wanted, part, parts)

    work = os.path.join(args.out, "work")
    os.makedirs(work, exist_ok=True)
    geofabrik = None
    if not args.source:
        with open(download(INDEX_URL, os.path.join(work, "index-v1.json")), encoding="utf-8") as f:
            geofabrik = json.load(f)

    started, done, failed = time.time(), [], []
    for number, city in enumerate(wanted):
        name = city["name"]
        if args.minutes and time.time() - started > args.minutes * 60:
            print("Out of time; run again to carry on.")
            break
        print("[%d/%d] %s" % (number + 1, len(wanted), name), flush=True)
        try:
            source = args.source
            if not source:
                urls = extracts_for(city, geofabrik)
                source = [os.path.join(work, re.sub(r"[^a-z0-9.]+", "_", u.split("//")[1])) for u in urls]
                for old in os.listdir(work):  # keep the disk from filling
                    if old.endswith(".pbf") and os.path.join(work, old) not in source:
                        os.remove(os.path.join(work, old))
                for number, (url, path) in enumerate(zip(urls, source)):
                    if not os.path.exists(path):
                        try:
                            download(url, path)
                        except OSError as error:
                            if number == 0:
                                raise
                            print("::warning::%s is missing a neighbour: %s" % (name, error))
                source = [p for p in source if os.path.exists(p)]
            core, far, near = build_city(city, source, work)
            path = os.path.join(args.out, file_name(city))
            hills = None
            if not args.source:  # a test file has no real ground under it
                try:
                    hills = relief(core["box"])
                except Exception as error:  # a map without hills beats no map
                    print("::warning::%s has no hills: %s" % (name, error))
            core["relief"] = hills is not None
            write_pack(path, core, far, near, hills)
        except Exception as error:  # one bad city must not end the run
            print("::warning::%s failed: %s" % (name, error))
            failed.append(name)
            with open(os.path.join(args.out, "failed.txt"), "a", encoding="utf-8") as f:
                f.write("%s: %s\n" % (name, str(error)[:200]))
            continue
        entry = {k: city.get(k, "") for k in ("name", "country", "lat", "lon", "money", "tz")}
        entry.update(file=os.path.basename(path), size=os.path.getsize(path), modes=core["modes"],
                     built=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M"))
        index[name] = entry
        done.append(name)
        with open(index_path, "w", encoding="utf-8") as f:
            json.dump({"version": 2, "cities": sorted(index.values(), key=lambda c: c["name"])},
                      f, ensure_ascii=False)
        print("   done: %.1f MB, %d lines, %d + %d tiles"
              % (entry["size"] / 1048576, len(core["lines"]), len(far), len(near)), flush=True)

    shutil.rmtree(work, ignore_errors=True)
    print("\nBuilt %d, failed %d.%s" % (len(done), len(failed),
                                        " Failed: " + ", ".join(failed) if failed else ""))
    return 0 if done or not failed else 1


if __name__ == "__main__":
    sys.exit(main())
