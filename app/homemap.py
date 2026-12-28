"""The home map under Settings, Location (docs/architecture.md): OpenStreetMap tiles around
the household's point and a circle as large as the place is uncertain.

**One inline SVG, no map library and no inline style.** The CSP forbids `style=` attributes, and
SVG geometry is attributes, not style: tiles are `<image>` elements at their world-pixel place,
the viewBox is centred on the point, and `preserveAspectRatio="xMidYMid slice"` keeps the point
in the middle of a box of any width. It draws with JavaScript off; hmc.js only redraws it after a
tap (the pin) or a zoom.

**Tiles come through HMC** (`/_hmc/tiles/z/x/y.png`), fetched once and cached under HMC_DATA. The
browser asks nothing of a third party, and OSM sees one small area once, not every page view.
OSM's tile policy wants an identifying User-Agent and no bulk download: a map is 15 tiles.
"""
from __future__ import annotations

import math
import urllib.request
from pathlib import Path

from . import config

TILE = 256
MIN_ZOOM, MAX_ZOOM = 2, 17
# The world-pixel box the server draws: wide enough for a desktop fold at scale 1, tall enough
# for the circle. A narrower box shows its middle (slice), so a phone loses only the sides.
W, H = 800, 240
CIRCLE_PX = 70          # the circle's radius on screen, before clamping the zoom
TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
USER_AGENT = "HMC (self-hosted household controller; one home map, cached)"
ATTRIBUTION = "© OpenStreetMap contributors"
CACHE = config.DATA / "tiles"


def world(lat: float, lon: float, z: int) -> tuple[float, float]:
    """Web Mercator pixel of (lat, lon) at zoom z."""
    n = TILE * 2 ** z
    s = math.sin(math.radians(max(-85.05, min(85.05, lat))))
    return (lon + 180) / 360 * n, (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n


def metres_per_px(lat: float, z: int) -> float:
    return 156543.03392 * math.cos(math.radians(lat)) / 2 ** z


def zoom_for(lat: float, radius_m: float) -> int:
    """The zoom at which the circle is about CIRCLE_PX on screen."""
    z = math.log2(156543.03392 * math.cos(math.radians(lat)) * CIRCLE_PX / radius_m)
    return max(MIN_ZOOM, min(MAX_ZOOM, int(z)))


def svg(home: dict, pin: tuple[float, float] | None = None, zoom: int | None = None) -> str:
    """The map for a Location (places.home); "" at precision none. `pin` is the operator's tap,
    drawn wherever it is: at city precision it does not count yet (no postcode), but it shows."""
    if home.get("precision", "none") == "none":
        return ""
    lat, lon, r = home["lat"], home["lon"], home["radius_m"]
    z = zoom if zoom is not None else zoom_for(lat, r)
    cx, cy = world(lat, lon, z)
    x0, y0 = cx - W / 2, cy - H / 2
    n = 2 ** z
    tiles = []
    for ty in range(int(y0 // TILE), int((y0 + H) // TILE) + 1):
        if 0 <= ty < n:
            for tx in range(int(x0 // TILE), int((x0 + W) // TILE) + 1):
                tiles.append(f'<image href="/_hmc/tiles/{z}/{tx % n}/{ty}.png" x="{tx * TILE}" y="{ty * TILE}" '
                             f'width="{TILE}" height="{TILE}"/>')
    rpx = r / metres_per_px(lat, z)
    mark = ""
    if pin:
        px, py = world(pin[0], pin[1], z)
        mark = f'<circle class="hmc-map-pin" cx="{px:.1f}" cy="{py:.1f}" r="6"/>'
    return (f'<svg class="hmc-map-svg" viewBox="{x0:.1f} {y0:.1f} {W} {H}" preserveAspectRatio="xMidYMid slice" '
            f'data-zoom="{z}" role="img" aria-label="Home, within {_distance(r)}">'
            f'{"".join(tiles)}<circle class="hmc-map-area" cx="{cx:.1f}" cy="{cy:.1f}" r="{rpx:.1f}"/>{mark}</svg>')


def _distance(m: float) -> str:
    return f"{m / 1000:.0f} km" if m >= 1000 else f"{m:.0f} m"


def caption(home: dict) -> str:
    """The line under the map: how close the point is, in words."""
    p = home.get("precision", "none")
    if p == "none":
        return "Choose a country to see it on the map."
    how = {"country": "the country", "city": "the city", "postcode": "the pinned postcode",
           "address": "the pinned address"}[p]
    tip = " Tap the map to pin the house; a pin counts once a postcode is set." if p in ("country", "city") else \
        " Tap the map to move the pin."
    return f"Within {_distance(home['radius_m'])}, from {how}.{tip if p != 'country' else ''}"


def tile_ok(z: int, x: int, y: int) -> bool:
    return MIN_ZOOM <= z <= MAX_ZOOM and 0 <= x < 2 ** z and 0 <= y < 2 ** z


def tile(z: int, x: int, y: int) -> bytes:
    """One tile's PNG, from the cache or fetched once. Raises OSError when OSM does not answer.
    Blocking: the caller runs it off the event loop."""
    path = CACHE / str(z) / str(x) / f"{y}.png"
    if path.is_file():
        return path.read_bytes()
    req = urllib.request.Request(TILE_URL.format(z=z, x=x, y=y), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=10) as r:
        body = r.read(1 << 20)
    if not body.startswith(b"\x89PNG"):
        raise OSError("not a PNG")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_bytes(body)
    tmp.replace(path)
    return body
