"""The dashboard's app icon, generated rather than shipped as a binary asset.

The payload has no static-asset directory: the landing page is one inline
document, and the release is a wheel inside a payload tree. A checked-in PNG
would need package-data wiring in ``pyproject.toml`` (genproj-owned, and
overwritten on every regeneration) or a path that only exists in a checkout.
Generating the icon in pure Python keeps it a module that ships with the code,
needs no dependency (no Pillow) and no build step, and gives every size from one
definition of the motif.

The motif is the thing the dashboard draws: a dark screen with a network pulse
running across it, its two ends marked as nodes. The pulse is green at one end
and blue at the other — the same two colours the bandwidth charts use for
download and upload — so the home-screen icon looks like the page it opens.

iOS takes the *square* 180x180 PNG and applies its own corner mask; it ignores
transparency on `apple-touch-icon`, so the PNG is opaque RGB throughout. The
SVG favicon carries the rounded rect instead, because a browser draws it
unmasked.
"""

from __future__ import annotations

import struct
import zlib
from functools import lru_cache

# The size iOS asks for (and the one the manifest advertises as 180x180).
APPLE_TOUCH_ICON_SIZE = 180

# All geometry is expressed in this square, and scaled to whatever size is
# requested. One definition, every size.
CANVAS = 180.0

# The background matches the landing page (#0f1117) so the launch screen and
# the icon do not flash different colours.
BG_TOP = (18, 23, 35)
BG_BOTTOM = (10, 13, 19)
GLOW = (80, 190, 150)
PULSE_START = (94, 224, 138)  # #5ee08a — the chart's download green
PULSE_END = (99, 179, 237)  # #63b3ed — the chart's upload blue

# The pulse polyline, left to right: lead-in, peak, trough, second peak, lead-out.
PULSE_POINTS = (
    (32.0, 98.0),
    (68.0, 98.0),
    (86.0, 56.0),
    (108.0, 132.0),
    (126.0, 64.0),
    (144.0, 98.0),
)
PULSE_HALF_WIDTH = 5.0
NODE_RADIUS = 8.5
NODE_POINTS = (PULSE_POINTS[0], PULSE_POINTS[-1])

# SVG markup for the same motif, served as the tab favicon and as the icon in
# any browser that prefers vector. The rounded rect is the favicon's own mask;
# iOS never sees this file because the touch icon is the PNG.
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 180">
<defs>
<linearGradient id="pulse" x1="32" y1="0" x2="144" y2="0" gradientUnits="userSpaceOnUse">
<stop offset="0" stop-color="#5ee08a"/>
<stop offset="1" stop-color="#63b3ed"/>
</linearGradient>
</defs>
<rect width="180" height="180" rx="40" fill="#0f1117"/>
<path d="M32 98 L68 98 L86 56 L108 132 L126 64 L144 98" fill="none"
      stroke="url(#pulse)" stroke-width="10" stroke-linecap="round"
      stroke-linejoin="round"/>
<circle cx="32" cy="98" r="8.5" fill="#5ee08a"/>
<circle cx="144" cy="98" r="8.5" fill="#63b3ed"/>
</svg>
"""


def _lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[float, float, float]:
    return (
        a[0] + (b[0] - a[0]) * t,
        a[1] + (b[1] - a[1]) * t,
        a[2] + (b[2] - a[2]) * t,
    )


def _seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    """Distance from a point to a line segment (the stroke is a capsule union)."""
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    cx, cy = ax + t * dx, ay + t * dy
    return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5


def _pulse_color(x: float) -> tuple[float, float, float]:
    # The gradient spans the pulse's own width, not the whole canvas.
    x0, x1 = PULSE_POINTS[0][0], PULSE_POINTS[-1][0]
    return _lerp(PULSE_START, PULSE_END, max(0.0, min(1.0, (x - x0) / (x1 - x0))))


def _render_rgb(size: int) -> bytes:
    """Rasterise the icon at ``size`` x ``size``, with analytic edge softness.

    The shapes are signed-distance functions, so coverage at a pixel is
    ``clamp(halfwidth - distance)`` scaled to pixel units — antialiased without
    supersampling, which keeps a 180 px render to ~32k cheap iterations.
    """
    scale = size / CANVAS
    rows: list[bytes] = []

    for y in range(size):
        ly = (y + 0.5) / scale
        row = bytearray()
        for x in range(size):
            lx = (x + 0.5) / scale

            # Background: vertical gradient, warmed by a soft radial glow behind
            # the pulse so the icon has some depth at home-screen contrast.
            bg = _lerp(BG_TOP, BG_BOTTOM, ly / CANVAS)
            gd = ((lx - 90.0) ** 2 + (ly - 92.0) ** 2) ** 0.5
            glow_a = max(0.0, 1.0 - gd / 105.0) ** 2 * 0.28
            r, g, b = _lerp(bg, GLOW, glow_a)

            # Pulse stroke: distance to the polyline, capsule joins and caps.
            d = min(
                _seg_dist(lx, ly, *PULSE_POINTS[i], *PULSE_POINTS[i + 1])
                for i in range(len(PULSE_POINTS) - 1)
            )
            a = max(0.0, min(1.0, (PULSE_HALF_WIDTH - d) * scale + 0.5))
            if a > 0:
                sr, sg, sb = _pulse_color(lx)
                r += (sr - r) * a
                g += (sg - g) * a
                b += (sb - b) * a

            # End nodes, drawn over the stroke like a node on a graph.
            for nx, ny in NODE_POINTS:
                nd = ((lx - nx) ** 2 + (ly - ny) ** 2) ** 0.5
                na = max(0.0, min(1.0, (NODE_RADIUS - nd) * scale + 0.5))
                if na > 0:
                    nr, ng, nb = _pulse_color(nx)
                    r += (nr - r) * na
                    g += (ng - g) * na
                    b += (nb - b) * na

            row.extend(
                (
                    int(max(0, min(255, round(r)))),
                    int(max(0, min(255, round(g)))),
                    int(max(0, min(255, round(b)))),
                )
            )
        rows.append(bytes(row))
    return b"".join(rows)


def _encode_png(rgb: bytes, size: int) -> bytes:
    """A minimal opaque 8-bit RGB PNG (colortype 2, no interlace)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    stride = size * 3
    raw = b"".join(b"\x00" + rgb[y * stride : (y + 1) * stride] for y in range(size))
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


@lru_cache(maxsize=8)
def png(size: int = APPLE_TOUCH_ICON_SIZE) -> bytes:
    """The icon as a PNG at ``size`` x ``size`` (cached per size)."""
    return _encode_png(_render_rgb(size), size)


@lru_cache(maxsize=1)
def ico() -> bytes:
    """A favicon ICO carrying the icon as 16/32/64 px PNG-in-ICO entries."""
    sizes = (16, 32, 64)
    images = [png(s) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = len(header) + 16 * len(sizes)
    entries = b""
    for s, data in zip(sizes, images):
        entries += struct.pack(
            "<BBBBHHII",
            s if s < 256 else 0,
            s if s < 256 else 0,
            0,
            0,
            1,
            32,
            len(data),
            offset,
        )
        offset += len(data)
    return header + entries + b"".join(images)


def manifest() -> dict:
    """The web app manifest: what iOS/Android read when added to a home screen."""
    return {
        "name": "netwatch-dash",
        "short_name": "netwatch",
        "description": "read-only view of the netwatch data files",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0f1117",
        "theme_color": "#0f1117",
        "icons": [
            {
                "src": "/apple-touch-icon.png",
                "sizes": "180x180",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": "/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable",
            },
        ],
    }
