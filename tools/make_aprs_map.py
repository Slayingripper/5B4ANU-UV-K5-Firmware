#!/usr/bin/env python3
"""Generate the APRS viewer map outline for the UV-K5 firmware.

Reads a geographic outline (GeoJSON polygon or CSV of lon,lat points),
simplifies it (Douglas-Peucker) to at most --max-points points, scales it
to the 120x32 px viewer map area, and either prints a C snippet or patches
ui/ui.c in place (APRS_MAP_POINTS array + APRS_MAP_* bounds defines).

Examples:
  # Cyprus from geoBoundaries (default bounds = data extent):
  python3 tools/make_aprs_map.py cyprus.geojson --patch ui/ui.c

  # Great Britain from a Natural Earth GeoJSON, at most 50 points:
  python3 tools/make_aprs_map.py gb.geojson --max-points 50 --patch ui/ui.c

  # Hand-made CSV outline (one "lon,lat" pair per line, '#' comments ok):
  python3 tools/make_aprs_map.py my_area.csv

After patching: rebuild (make) and flash. Flash budget warning: the
current firmware has only ~56 bytes spare, so every extra map point
(2 bytes) beyond ~57 needs room freed elsewhere (see APRS_MAP.md).
"""
import argparse
import json
import math
import re
import sys


def load_geojson(path):
    data = json.load(open(path))
    geoms = []
    if data.get('type') == 'FeatureCollection':
        geoms = [f['geometry'] for f in data['features'] if f.get('geometry')]
    elif data.get('type') == 'Feature':
        geoms = [data['geometry']]
    else:
        geoms = [data]
    rings = []
    for g in geoms:
        if g['type'] == 'Polygon':
            rings.append(g['coordinates'][0])
        elif g['type'] == 'MultiPolygon':
            for poly in g['coordinates']:
                rings.append(poly[0])
    if not rings:
        raise SystemExit("no polygon rings found in GeoJSON")
    ring = max(rings, key=len)
    return [(float(x), float(y)) for x, y in ring]


def load_csv(path):
    pts = []
    for line in open(path):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.replace(';', ',').split(',')
        try:
            lon, lat = float(parts[0]), float(parts[1])
        except (ValueError, IndexError):
            continue  # header or junk line
        pts.append((lon, lat))
    if len(pts) < 3:
        raise SystemExit("CSV needs at least 3 lon,lat points")
    return pts


def load_outline(path):
    if path.lower().endswith('.csv'):
        return load_csv(path)
    return load_geojson(path)


def linearise(ring):
    if ring[0] != ring[-1]:
        ring = ring + [ring[0]]
    start = min(range(len(ring)), key=lambda i: ring[i][0])
    return ring[start:] + ring[1:start + 1]


def dp_simplify(pts, eps):
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        ax, ay = pts[i]
        bx, by = pts[j]
        dx, dy = bx - ax, by - ay
        denom = dx * dx + dy * dy
        dmax, imax = -1.0, -1
        for k in range(i + 1, j):
            px, py = pts[k]
            if denom == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > dmax:
                dmax, imax = d, k
        if dmax > eps and imax > 0:
            keep[imax] = True
            stack.append((i, imax))
            stack.append((imax, j))
    return [p for p, k in zip(pts, keep) if k]


def simplify_to(ring, max_points, eps_override=None):
    lin = linearise(ring)
    if eps_override is not None:
        simp = dp_simplify(lin, eps_override)
    else:
        eps = 0.002
        simp = dp_simplify(lin, eps)
        while len(simp) - 1 > max_points and eps < 1.0:
            eps *= 1.4
            simp = dp_simplify(lin, eps)
    pts = simp[:-1]  # drop closing duplicate
    return pts


def scale_points(pts, bounds):
    lon_min, lon_span, lat_max, lat_span = bounds
    out = []
    for lon, lat in pts:
        x = round((lon - lon_min) / lon_span * 119)
        y = round((lat_max - lat) / lat_span * 31)
        p = (max(0, min(119, x)), max(0, min(31, y)))
        if not out or out[-1] != p:
            out.append(p)
    if len(out) > 1 and out[0] == out[-1]:
        out.pop()
    return out


def format_array(pts):
    flat = [v for p in pts for v in p]
    lines = []
    for i in range(0, len(flat), 20):
        lines.append("    " + ", ".join(str(v) for v in flat[i:i + 20]) +
                     ("," if i + 20 < len(flat) else ""))
    return "static const uint8_t APRS_MAP_POINTS[] = {\n" + "\n".join(lines) + "\n};"


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('input', help='GeoJSON (.geojson) or CSV (lon,lat per line) outline')
    ap.add_argument('--max-points', type=int, default=57,
                    help='point budget (default 57, ~114 flash bytes)')
    ap.add_argument('--epsilon', type=float, default=None,
                    help='Douglas-Peucker tolerance in degrees (default: auto-fit max-points)')
    ap.add_argument('--patch', metavar='UI_C', default=None,
                    help='patch this ui.c in place (array + bounds defines)')
    args = ap.parse_args()

    ring = load_outline(args.input)
    simp = simplify_to(ring, args.max_points, args.epsilon)
    lons = [p[0] for p in ring]
    lats = [p[1] for p in ring]
    lon_min, lon_max = min(lons), max(lons)
    lat_min, lat_max = min(lats), max(lats)
    bounds = (lon_min, lon_max - lon_min, lat_max, lat_max - lat_min)
    scaled = scale_points(simp, bounds)

    lon_min_u = round(lon_min * 1_000_000)
    lon_span_u = round((lon_max - lon_min) * 1_000_000)
    lat_max_u = round(lat_max * 1_000_000)
    lat_span_u = round((lat_max - lat_min) * 1_000_000)

    snippet = (
        f"#define APRS_MAP_LON_MIN_UDEG {lon_min_u}\n"
        f"#define APRS_MAP_LON_SPAN_UDEG {lon_span_u}\n"
        f"#define APRS_MAP_LAT_MAX_UDEG {lat_max_u}\n"
        f"#define APRS_MAP_LAT_SPAN_UDEG {lat_span_u}\n"
        + format_array(scaled)
    )
    print(f"points: {len(scaled)} (data bytes: {len(scaled) * 2})")
    print(f"bounds: lon {lon_min:.3f}..{lon_max:.3f}  lat {lat_min:.3f}..{lat_max:.3f}")
    if len(scaled) > 57:
        print("WARNING: >57 points — current firmware has ~56 B spare; "
              "you will need to free flash elsewhere or reduce --max-points.")

    if args.patch:
        src = open(args.patch).read()
        newsrc, n1 = re.subn(
            r"static const uint8_t APRS_MAP_POINTS\[\] = \{.*?\};",
            format_array(scaled), src, count=1, flags=re.S)
        if n1 != 1:
            raise SystemExit(f"APRS_MAP_POINTS array not found in {args.patch}")
        for name, val in (("APRS_MAP_LON_MIN_UDEG", lon_min_u),
                          ("APRS_MAP_LON_SPAN_UDEG", lon_span_u),
                          ("APRS_MAP_LAT_MAX_UDEG", lat_max_u),
                          ("APRS_MAP_LAT_SPAN_UDEG", lat_span_u)):
            newsrc, n = re.subn(rf"#define {name} \d+", f"#define {name} {val}", newsrc, count=1)
            if n != 1:
                raise SystemExit(f"{name} define not found in {args.patch}")
        open(args.patch, 'w').write(newsrc)
        print(f"patched {args.patch} — now rebuild (make) and flash.")
    else:
        print("\n--- paste into ui/ui.c (replace existing defines + array) ---\n")
        print(snippet)


if __name__ == '__main__':
    main()
