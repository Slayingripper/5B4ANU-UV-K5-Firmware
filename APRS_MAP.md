# APRS mailbox, map viewer, and custom maps

Decoded APRS packets are stored in an 8-packet mailbox (newest first).
While unread packets are waiting, a **mail envelope icon** appears in the
status bar (lowest priority slot, left of the battery — it yields to
key-lock / F-key / mute / backlight / USB-charge icons). Open
**MENU → RxMsg** to view stored packets: UP/DN pages through them, EXIT
returns to the main screen. Opening the viewer marks packets read (the
icon clears); the packets themselves stay stored until pushed out by
newer ones. The RxMsg menu item shows `unread/total` (e.g. `5/8`).

![Decode overlay with mail icon](screenshots/aprs_decode_overlay.png)

*Main screen just after a decode: overlay box with the packet, mail
envelope lit in the status bar.*

## Position map

If the selected packet carries a position, the viewer draws a schematic
map of Cyprus (outline from OpenStreetMap via geoBoundaries, simplified
to 57 points) across the top half of the screen, with a **marker at the
packet's coordinates** and the packet text below. Text-only packets
(status, messages) use the plain text layout. Marker resolution is
~2 km/px horizontally — schematic, not street-level mapping. Positions
outside the map bounds are clamped to the nearest edge.

![Cyprus map viewer with marker](screenshots/aprs_map_viewer.png)

*Position packet in the viewer: Cyprus outline, marker inland near
Nicosia for the home beacon coordinates.*

![Text packet viewer](screenshots/aprs_text_viewer.png)

*Non-position packet in the viewer.*

## Making your own map

The outline is data, not code: `tools/make_aprs_map.py` converts any
polygon outline into the firmware's scaled point array and bounds
constants.

Inputs (pick any):

- **GeoJSON** — e.g. a country outline from
  [geoBoundaries](https://www.geoboundaries.org) (`gbOpen/<ISO>/ADM0`) or
  Natural Earth. Polygon/MultiPolygon; the largest exterior ring is used.
- **CSV** — one `lon,lat` pair per line (`#` comments allowed), in ring
  order (last point need not repeat the first).

Usage:

```
# Cyprus (57 points, patches ui/ui.c in place):
python3 tools/make_aprs_map.py cyprus.geojson --patch ui/ui.c

# Great Britain, at most 50 points:
python3 tools/make_aprs_map.py gb.geojson --max-points 50 --patch ui/ui.c

# Print the C snippet instead of patching:
python3 tools/make_aprs_map.py my_area.csv
```

The tool simplifies the outline (Douglas–Peucker, auto-fitting the point
budget), scales it to the 120×32 px map area, computes the lon/lat bounds
constants (`APRS_MAP_LON_MIN_UDEG`, `APRS_MAP_LON_SPAN_UDEG`,
`APRS_MAP_LAT_MAX_UDEG`, `APRS_MAP_LAT_SPAN_UDEG` in `ui/ui.c`) from the
outline extent, and rewrites the `APRS_MAP_POINTS` array. Marker
placement uses the same bounds, so the marker always lands correctly
relative to the outline.

Then rebuild and flash as usual (`make`, flash `f4hwn.bin`).

**Flash budget:** the firmware currently has only ~56 bytes spare, and
each map point costs 2 bytes. Stay at or below ~57 points, or free space
elsewhere first (the linker will report overflow otherwise). The tool
warns when the point count exceeds the budget.

**Attribution:** the in-tree Cyprus outline derives from geoBoundaries
ADM0 (OpenStreetMap contributors, ODbL), simplified by the tool above.
If you redistribute a map generated from OSM data, keep the ODbL
attribution.
