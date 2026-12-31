"""Shading for hills and mountains, from the public Terrain Tiles elevation set
(https://registry.opendata.aws/terrain-tiles/). Flat cities get none."""
import io
import math
import urllib.request

import numpy as np
from PIL import Image

URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
ZOOM = 11            # about 75 m a pixel at the equator
WIDTH = 900          # pixels across the finished picture
HILLY = 120.0        # metres between the low and high ground worth drawing


def fetch(z, x, y):
    request = urllib.request.Request(URL.format(z=z, x=x, y=y), headers={"User-Agent": "MetroWorldPacks/2"})
    with urllib.request.urlopen(request, timeout=60) as reply:
        return Image.open(io.BytesIO(reply.read())).convert("RGB")


def mercator(lat, world):
    return (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * world


def heights(box, get=fetch):
    """Metres above the sea on an even grid over (south, west, north, east)."""
    south, west, north, east = box
    world = 256 * 2 ** ZOOM
    left, right = (west + 180) / 360 * world, (east + 180) / 360 * world
    top, bottom = mercator(north, world), mercator(south, world)
    x0, x1 = int(left // 256), int(right // 256)
    y0, y1 = int(top // 256), int(bottom // 256)
    sheet = Image.new("RGB", ((x1 - x0 + 1) * 256, (y1 - y0 + 1) * 256))
    for x in range(x0, x1 + 1):
        for y in range(y0, y1 + 1):
            sheet.paste(get(ZOOM, x, y), ((x - x0) * 256, (y - y0) * 256))
    rgb = np.asarray(sheet, np.float32)
    ground = rgb[..., 0] * 256 + rgb[..., 1] + rgb[..., 2] / 256 - 32768
    wide = WIDTH
    squeeze = math.cos(math.radians((south + north) / 2))
    tall = max(2, round(wide * (north - south) / ((east - west) * squeeze)))
    xs = np.linspace(left, right, wide) - x0 * 256
    ys = np.array([mercator(lat, world) for lat in np.linspace(north, south, tall)]) - y0 * 256
    columns = np.clip(xs.astype(int), 0, ground.shape[1] - 1)
    rows = np.clip(ys.astype(int), 0, ground.shape[0] - 1)
    return np.maximum(ground[np.ix_(rows, columns)], 0)  # the sea bed stays flat


def shade(ground, metres_per_pixel):
    """A see-through picture: slopes facing north-west are lit, the others shaded.
    None where the land is too flat to be worth it."""
    if np.percentile(ground, 98) - np.percentile(ground, 2) < HILLY:
        return None
    smooth = Image.fromarray(ground).resize((ground.shape[1] // 2, ground.shape[0] // 2), Image.BILINEAR)
    ground = np.asarray(smooth.resize((ground.shape[1], ground.shape[0]), Image.BICUBIC), np.float32)
    down, across = np.gradient(ground, metres_per_pixel)
    light = np.clip((across + down) * 1.8, -1, 1)
    height = np.clip(ground / max(np.percentile(ground, 99), 1), 0, 1)
    alpha = np.where(light < 0, -light * 110, light * 90)
    tone = np.where(light > 0, 255.0, 30.0)  # rising to the south-east means facing north-west
    # Higher ground also takes a slight tint, so ranges stand out from far away.
    alpha = np.clip(alpha + height * 22, 0, 130)
    grey = np.where(np.abs(light) < 0.06, 120.0, tone)
    picture = np.dstack([grey, alpha]).astype(np.uint8)
    return Image.fromarray(picture, "LA")


def relief(box, get=fetch):
    """PNG bytes for a city's map, or None."""
    south, west, north, east = box
    ground = heights(box, get)
    metres = (east - west) * 111320 * math.cos(math.radians((south + north) / 2)) / ground.shape[1]
    picture = shade(ground, metres)
    if picture is None:
        return None
    out = io.BytesIO()
    picture.save(out, "PNG", optimize=True)
    return out.getvalue()
