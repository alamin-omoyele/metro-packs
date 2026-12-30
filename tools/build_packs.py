#!/usr/bin/env python3
"""Builds "city packs": one zip per city that the game downloads ready-made.

    python3 tools/build_packs.py --cities Lagos Dakar London
    python3 tools/build_packs.py --all

A pack holds core.json (lines, water, airports, landmarks) and tiles/X_Y.json
(roads, parks, land use), so the game only loads what is on screen.
Map data (c) OpenStreetMap contributors, ODbL.
"""
import argparse, datetime, json, math, os, re, sys, time, zipfile
import urllib.error, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TILE = 0.05  # degrees; must match scripts/tiles.gd
SERVERS = ["https://overpass-api.de/api/interpreter",
           "https://overpass.private.coffee/api/interpreter"]
PALETTE = ["#3ea0ff", "#ff5c6c", "#4cd97b", "#ffb347", "#c38bff", "#2fd6d0", "#ff7ac8", "#e6e65a"]
ROUTES = ('rel["route"~"^(subway|light_rail|tram)$"]({b});'
          'rel["route"="train"]["service"!~"^(long_distance|high_speed|night)$"]({b});')
PAUSE = 4.0


class Failed(Exception):
    pass


def slug(name):
    """Same rule as Game.slug in the game."""
    return name.lower().replace(" ", "_").replace(".", "").replace(",", "")


# ------------------------------------------------------------ asking OpenStreetMap

def ask(query, servers, attempts=4):
    agent = "MetroWorldPacks/1.0 " + os.environ.get("GITHUB_REPOSITORY", "(personal game project)")
    why = ""
    for attempt in range(attempts):
        request = urllib.request.Request(
            servers[attempt % len(servers)], urllib.parse.urlencode({"data": query}).encode(),
            {"User-Agent": agent})
        try:
            with urllib.request.urlopen(request, timeout=400) as reply:
                data = json.load(reply)
            time.sleep(PAUSE)
            if "remark" not in data:  # a remark means the server gave up part way
                return data["elements"]
            why = data["remark"][:120]
        except (urllib.error.URLError, OSError, ValueError) as error:
            why = str(error)[:120]
        wait = PAUSE * 4 * (attempt + 1)
        print("      retrying in %ds (%s)" % (wait, why), flush=True)
        time.sleep(wait)
    raise Failed(why)


def ask_area(template, box, servers, depth=0):
    """Asks for a box; if the server can't manage it, asks for four quarters."""
    s, w, n, e = box
    query = "[out:json][timeout:300][maxsize:536870912];" + template.format(b="%f,%f,%f,%f" % box)
    try:
        return ask(query, servers, attempts=3)
    except Failed:
        if depth >= 2:
            raise
    print("      splitting the area into four", flush=True)
    found, seen = [], set()
    lat, lon = (s + n) / 2, (w + e) / 2
    for quarter in [(s, w, lat, lon), (s, lon, lat, e), (lat, w, n, lon), (lat, lon, n, e)]:
        for item in ask_area(template, quarter, servers, depth + 1):
            key = (item.get("type"), item.get("id"))
            if key not in seen:
                seen.add(key)
                found.append(item)
    return found


# ------------------------------------------------------------ shapes

def point(p):
    return [round(p["lon"], 5), round(p["lat"], 5)]


def points(geometry):
    return [point(p) for p in geometry if p]


def gap(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def simplify(path, tolerance=0.00008):
    """Drops points that barely change the shape (Douglas-Peucker)."""
    if len(path) < 3:
        return path
    keep = [False] * len(path)
    keep[0] = keep[-1] = True
    stack = [(0, len(path) - 1)]
    while stack:
        first, last = stack.pop()
        ax, ay = path[first]
        dx, dy = path[last][0] - ax, path[last][1] - ay
        length = dx * dx + dy * dy
        worst, at = tolerance, None
        for i in range(first + 1, last):
            px, py = path[i][0] - ax, path[i][1] - ay
            t = max(0.0, min(1.0, (px * dx + py * dy) / length)) if length else 0.0
            d = math.hypot(px - t * dx, py - t * dy)
            if d > worst:
                worst, at = d, i
        if at is not None:
            keep[at] = True
            stack += [(first, at), (at, last)]
    return [p for p, k in zip(path, keep) if k]


def ring(path, smallest=0.0):
    """A closed way as an open ring, or None if it is too small or not closed."""
    if len(path) < 4 or path[0] != path[-1]:
        return None
    lons, lats = [p[0] for p in path], [p[1] for p in path]
    if max(lons) - min(lons) < smallest and max(lats) - min(lats) < smallest:
        return None
    half = len(path) // 2  # simplify the two halves so the ends don't collapse
    out = simplify(path[:half + 1])[:-1] + simplify(path[half:])[:-1]
    return out if len(out) > 2 else None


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


def rings(pieces):
    """Joins the outline pieces of a lake into closed rings."""
    left, closed = [list(p) for p in pieces if len(p) > 1], []
    while left:
        out = left.pop()
        while out[0] != out[-1]:
            for i, p in enumerate(left):
                if out[-1] in (p[0], p[-1]):
                    if p[0] != out[-1]:
                        p.reverse()
                    out += p[1:]
                    del left[i]
                    break
            else:
                break
        if out[0] == out[-1] and len(out) > 3:
            closed.append(out[:-1])
    return closed


# ------------------------------------------------------------ lines

def read_lines(elements):
    nodes = {e["id"]: e for e in elements if e["type"] == "node"}
    routes = []
    for rel in elements:
        if rel["type"] != "relation":
            continue
        stops, pieces = [], []
        for m in rel.get("members", []):
            role = m.get("role", "")
            if m["type"] == "node" and role.startswith("stop"):
                node = nodes.get(m["ref"])
                if node:
                    tags = node.get("tags", {})
                    name = tags.get("name:en", tags.get("name", ""))
                    if name and (not stops or stops[-1][0] != name):
                        stops.append([name, point(node)])
            elif m["type"] == "way" and not role.startswith("platform") and "geometry" in m:
                piece = points(m["geometry"])
                if len(piece) > 1:
                    pieces.append(piece)
        if len(stops) > 1 and pieces:
            routes.append((rel.get("tags", {}), stops, pieces))
    # One line is usually mapped once per direction: keep the longest version,
    # plus any branch that adds at least two stations of its own.
    routes.sort(key=lambda r: -len(r[1]))
    result, covered = [], {}
    for tags, stops, pieces in routes:
        key = tags.get("name", "").split(":")[0].strip() or str(tags.get("ref", "Line"))
        seen = covered.get(key)
        branch = seen is not None
        if branch and sum(s[0] not in seen for s in stops) < 2:
            continue
        covered.setdefault(key, set()).update(s[0] for s in stops)
        label = "%s (to %s)" % (key, stops[-1][0]) if branch else key
        mode = {"tram": "tram", "train": "train"}.get(tags.get("route"), "metro")
        colour = tags.get("colour", PALETTE[(len(covered) - 1) % len(PALETTE)])
        result.append({"name": label, "mode": mode, "color": colour,
                       "track": chain(pieces), "stations": stops})
    return result


def inside(p, box):
    s, w, n, e = box
    return s <= p[1] <= n and w <= p[0] <= e


def nearest(path, p):
    return min(range(len(path)), key=lambda i: gap(path[i], p))


def clip_line(line, box):
    """Cuts a long-distance line down to the city. Returns (line, exits)."""
    runs, run = [], []
    for p in line["track"]:
        if inside(p, box):
            run.append(p)
        elif run:
            runs.append(run)
            run = []
    if run:
        runs.append(run)
    if not runs:
        return None, []
    track = max(runs, key=len)
    stations = [s for s in line["stations"]
                if inside(s[1], box) and gap(track[nearest(track, s[1])], s[1]) < 0.01]
    if len(track) < 2 or len(stations) < 2:
        return None, []
    exits = []
    for terminus in (line["stations"][0], line["stations"][-1]):
        if not inside(terminus[1], box):
            # Which end of the kept track heads towards that terminus.
            full = line["track"]
            there = nearest(full, terminus[1])
            ends = [track[0], track[-1]]
            end = min(ends, key=lambda p: abs(full.index(p) - there))
            exits.append([terminus[0], end, line["name"]])
    return dict(line, track=track, stations=stations), exits


def city_box(city, lines):
    local = [p for l in lines if l["mode"] != "train" for p in l["track"]]
    if not local:  # trains only: stay around the city centre
        return (city["lat"] - 0.15, city["lon"] - 0.2, city["lat"] + 0.15, city["lon"] + 0.2)
    lons, lats = [p[0] for p in local], [p[1] for p in local]
    return (min(lats) - 0.03, min(lons) - 0.05, max(lats) + 0.03, max(lons) + 0.05)


# ------------------------------------------------------------ one city

def tile_of(p):
    return "%d_%d" % (math.floor(p[0] / TILE), math.floor(p[1] / TILE))


def tile_for(tiles, key):
    return tiles.setdefault(key, {"roads": [], "green": [], "land": []})


def add_road(tiles, kind, path):
    """Splits a road where it crosses from one tile into the next."""
    start = 0
    for i in range(1, len(path)):
        if tile_of(path[i]) != tile_of(path[start]):
            tile_for(tiles, tile_of(path[start]))["roads"].append([kind, path[start:i + 1]])
            start = i
    if len(path) - start > 1:
        tile_for(tiles, tile_of(path[start]))["roads"].append([kind, path[start:]])


def centre(shape):
    return [sum(p[0] for p in shape) / len(shape), sum(p[1] for p in shape) / len(shape)]


def build_city(city, servers):
    name = city["name"]
    around = (city["lat"] - 0.25, city["lon"] - 0.35, city["lat"] + 0.25, city["lon"] + 0.35)
    print("   lines", flush=True)
    query = "[out:json][timeout:300];(%s)->.r;.r out geom;node(r.r);out;"
    found = read_lines(ask(query % ROUTES.format(b="%f,%f,%f,%f" % around), servers))

    # A city that ships with the game keeps its hand-checked lines, so saves still match.
    built_in = os.path.join(ROOT, "data", "cities", slug(name) + ".json")
    base = {}
    if os.path.exists(built_in):
        with open(built_in, encoding="utf-8") as f:
            base = json.load(f)
        found = base["lines"] + [l for l in found if l["mode"] != "metro"]
        for line in base["lines"]:
            line.setdefault("mode", "metro")
    if not found:
        raise Failed("no metro, tram or train lines are mapped here")

    box = city_box(city, found)
    lines, exits = [], []
    for line in found:
        if line["mode"] == "train" and not all(inside(p, box) for p in line["track"]):
            line, ways_out = clip_line(line, box)
            exits += ways_out
        if line:
            lines.append(line)
    if not lines:
        raise Failed("no line has two stations inside the city")

    tiles = {}
    print("   water", flush=True)
    water, shores = [], []
    for e in ask_area('(way["natural"~"^(water|coastline)$"]({b});relation["natural"="water"]({b}););out geom;',
                      box, servers):
        if e["type"] == "relation":
            outer, inner = [], []
            for m in e.get("members", []):
                if "geometry" in m:
                    (inner if m.get("role") == "inner" else outer).append(points(m["geometry"]))
            islands = rings(inner)
            for i, shape in enumerate(rings(outer)):
                water.append([simplify(shape)] + (islands if i == 0 else []))
        else:
            path = points(e.get("geometry", []))
            if e.get("tags", {}).get("natural") == "coastline":
                shores.append(simplify(path))
            elif ring(path, 0.0004):
                water.append([ring(path)])

    print("   parks and land use", flush=True)
    for e in ask_area('(way["leisure"~"^(park|nature_reserve|golf_course)$"]({b});'
                      'way["natural"~"^(wood|beach)$"]({b});'
                      'way["landuse"~"^(forest|grass|recreation_ground|residential|commercial|retail|industrial)$"]({b}););out geom;',
                      box, servers):
        shape = ring(points(e.get("geometry", [])), 0.001)
        if not shape:
            continue
        use = e.get("tags", {}).get("landuse", "")
        tile = tile_for(tiles, tile_of(centre(shape)))
        if use in ("residential", "commercial", "retail", "industrial"):
            tile["land"].append(["commercial" if use == "retail" else use, shape])
        else:
            tile["green"].append(shape)

    print("   roads", flush=True)
    for e in ask_area('way["highway"~"^(motorway|trunk|primary|secondary)$"]({b});out geom;', box, servers):
        path = simplify(points(e.get("geometry", [])))
        if len(path) > 1:
            add_road(tiles, e.get("tags", {}).get("highway", "primary"), path)

    print("   airports", flush=True)
    airports, runways = [], []
    for e in ask_area('(way["aeroway"~"^(aerodrome|runway)$"]({b});relation["aeroway"="aerodrome"]({b}););out geom;',
                      box, servers):
        tags = e.get("tags", {})
        title = tags.get("name:en", tags.get("name", ""))
        if tags.get("aeroway") == "runway":
            runways.append(points(e.get("geometry", [])))
            continue
        if e["type"] == "relation":
            outlines = rings([points(m["geometry"]) for m in e.get("members", [])
                              if "geometry" in m and m.get("role") != "inner"])
        else:
            outlines = [ring(points(e.get("geometry", [])))]
        for shape in outlines:
            if shape:
                airports.append([title, shape])

    print("   landmarks", flush=True)
    marks, names = [], set()
    for e in ask_area('(nwr["tourism"~"^(attraction|museum)$"]["wikidata"]({b});'
                      'nwr["historic"="monument"]["wikidata"]({b}););out center 400;', box, servers):
        tags = e.get("tags", {})
        title = tags.get("name:en", tags.get("name", ""))
        at = e.get("center", e)
        if not title or title in names or "lat" not in at:
            continue
        names.add(title)
        near = min(gap(s[1], point(at)) for l in lines for s in l["stations"])
        if near < 0.012:
            marks.append((near, title, point(at)))
    marks = [[t, p] for _, t, p in sorted(marks)[:20]]

    print("   tunnels and bridges", flush=True)
    sections = []
    query = "[out:json][timeout:300];(%s)->.r;(way(r.r)[\"tunnel\"];way(r.r)[\"bridge\"];);out geom;"
    for e in ask(query % ROUTES.format(b="%f,%f,%f,%f" % box), servers):
        path = simplify(points(e.get("geometry", [])))
        if len(path) > 1 and any(inside(p, box) for p in path):
            sections.append(["tunnel" if e.get("tags", {}).get("tunnel", "no") != "no" else "bridge", path])

    core = {"format": 1, "city": name, "lat": city["lat"], "lon": city["lon"],
            "modes": sorted({l["mode"] for l in lines}), "lines": lines,
            "water": water + base.get("water", []), "shores": shores,
            "airports": airports, "runways": runways, "sections": sections, "exits": exits,
            "landmarks": marks or base.get("landmarks", []),
            "buildings": base.get("buildings", []), "box": list(box), "tiles": sorted(tiles)}
    return core, tiles


def write_pack(path, core, tiles):
    part = path + ".part"
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as pack:
        pack.writestr("core.json", json.dumps(core, separators=(",", ":"), ensure_ascii=False))
        for key, tile in tiles.items():
            pack.writestr("tiles/%s.json" % key, json.dumps(tile, separators=(",", ":")))
    os.replace(part, path)


# ------------------------------------------------------------ the whole run

def file_name(city):
    """Release downloads dislike accents and odd characters."""
    plain = re.sub(r"[^a-z0-9]+", "_", slug(city["name"]).encode("ascii", "ignore").decode())
    return plain.strip("_") + ".zip"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--cities", nargs="*", default=[], help="city names, as in data/cities.json")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--out", default=os.path.join(ROOT, "packs"))
    parser.add_argument("--max-age", type=int, default=25, help="with --all, skip packs newer than this")
    parser.add_argument("--minutes", type=int, default=0, help="stop starting new cities after this long")
    parser.add_argument("--server", action="append", help="use this Overpass server")
    args = parser.parse_args(argv)

    with open(os.path.join(ROOT, "data", "cities.json"), encoding="utf-8") as f:
        catalogue = json.load(f)
    by_name = {slug(c["name"]): c for c in catalogue}
    if args.all:
        wanted = catalogue
    else:
        unknown = [n for n in args.cities if slug(n) not in by_name]
        if unknown or not args.cities:
            parser.error("unknown or missing city: %s" % ", ".join(unknown or ["use --cities or --all"]))
        wanted = [by_name[slug(n)] for n in args.cities]

    os.makedirs(args.out, exist_ok=True)
    index_path = os.path.join(args.out, "index.json")
    index = {}
    if os.path.exists(index_path):
        with open(index_path, encoding="utf-8") as f:
            index = {c["name"]: c for c in json.load(f)["cities"]}

    started, done, failed = time.time(), [], []
    # Never-built cities first, then the oldest, so repeat runs finish the list.
    wanted = sorted(wanted, key=lambda c: index.get(c["name"], {}).get("built", ""))
    for number, city in enumerate(wanted):
        name = city["name"]
        old = index.get(name)
        if args.all and old:
            age = datetime.date.today() - datetime.date.fromisoformat(old["built"])
            if age.days < args.max_age:
                continue
        if args.minutes and time.time() - started > args.minutes * 60:
            print("Out of time; run again to carry on.")
            break
        print("[%d/%d] %s" % (number + 1, len(wanted), name), flush=True)
        try:
            core, tiles = build_city(city, args.server or SERVERS)
            path = os.path.join(args.out, file_name(city))
            write_pack(path, core, tiles)
        except Exception as error:  # one bad city must not end the run
            print("   FAILED: %s" % error)
            failed.append(name)
            continue
        entry = {k: city.get(k, "") for k in ("name", "country", "lat", "lon", "money", "tz")}
        entry.update(file=os.path.basename(path), size=os.path.getsize(path),
                     built=datetime.date.today().isoformat(), modes=core["modes"])
        index[name] = entry
        done.append(name)
        with open(index_path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "cities": sorted(index.values(), key=lambda c: c["name"])},
                      f, ensure_ascii=False)
        print("   done: %d KB, %d lines, %d tiles" % (entry["size"] // 1024, len(core["lines"]), len(tiles)))

    print("\nBuilt %d, failed %d.%s" % (len(done), len(failed),
                                        " Failed: " + ", ".join(failed) if failed else ""))
    return 0 if done or not failed else 1


if __name__ == "__main__":
    sys.exit(main())
