"""Convertarr tray icon generation (Phase 1 placeholder art).

Violet rounded square, white C made of two conversion arrows around a play
triangle — approximated with a tiny pure-Python rasterizer so no Pillow is
required. Writes PNG (and ICO wrapping the PNG on Windows).
"""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

SIZE = 64


def _png_bytes_sized(pixels: list[list[tuple]], size: int) -> bytes:
    raw = b""
    for row in pixels:
        raw += b"\x00" + b"".join(struct.pack("BBBB", *px) for px in row)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _draw_sized(size: int) -> list[list[tuple]]:
    """The Convertarr mark at any size (geometry scales from the 64px original).

    Apple touch icons must be opaque: the rounded square fills the
    full canvas on the dark brand background (iOS masks corners
    itself, and transparency renders black).
    """
    import math
    scale = size / 64.0
    px = [[DARK for _ in range(size)] for _ in range(size)]
    cx = cy = size / 2
    r = 12 * scale
    for y in range(size):
        for x in range(size):
            dx = max(r - x, x - (size - 1 - r), 0)
            dy = max(r - y, y - (size - 1 - r), 0)
            if dx * dx + dy * dy <= r * r:
                px[y][x] = VIOLET
    for y in range(size):
        for x in range(size):
            dx, dy = x - cx, y - cy
            dist = math.hypot(dx, dy)
            ang = math.degrees(math.atan2(dy, dx))
            if 15 * scale <= dist <= 21 * scale and not (-38 <= ang <= 38):
                px[y][x] = WHITE
    for (ax, ay) in ((50 * scale, 22 * scale), (50 * scale, 42 * scale)):
        reach = max(1, int(4 * scale))
        for dy in range(-reach, reach + 1):
            for dx in range(-reach, reach + 1):
                if abs(dx) + abs(dy) <= reach and 0 <= int(ax) + dx < size and 0 <= int(ay) + dy < size:
                    px[int(ay) + dy][int(ax) + dx] = WHITE
    for y in range(size):
        for x in range(size):
            if 27 * scale <= x <= 40 * scale and abs(y - cy) <= (x - 27 * scale) * 0.62 + scale:
                px[y][x] = WHITE
    return px


def render_png(size: int) -> bytes:
    return _png_bytes_sized(_draw_sized(size), size)
VIOLET = (139, 92, 246, 255)
DARK = (42, 30, 77, 255)
WHITE = (255, 255, 255, 255)
TRANSPARENT = (0, 0, 0, 0)


def _png_bytes(pixels: list[list[tuple]]) -> bytes:
    raw = b""
    for row in pixels:
        raw += b"\x00" + b"".join(struct.pack("BBBB", *px) for px in row)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _draw() -> list[list[tuple]]:
    px = [[TRANSPARENT for _ in range(SIZE)] for _ in range(SIZE)]
    cx = cy = SIZE / 2
    # rounded square
    r = 12
    for y in range(SIZE):
        for x in range(SIZE):
            dx = max(r - x, x - (SIZE - 1 - r), 0)
            dy = max(r - y, y - (SIZE - 1 - r), 0)
            if dx * dx + dy * dy <= r * r:
                px[y][x] = VIOLET
    # C ring (open on the right)
    import math
    for y in range(SIZE):
        for x in range(SIZE):
            dx, dy = x - cx, y - cy
            dist = math.hypot(dx, dy)
            ang = math.degrees(math.atan2(dy, dx))
            if 15 <= dist <= 21 and not (-38 <= ang <= 38):
                px[y][x] = WHITE
    # arrowheads at the C opening
    for (ax, ay) in ((50, 22), (50, 42)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                if abs(dx) + abs(dy) <= 4 and 0 <= ax + dx < SIZE and 0 <= ay + dy < SIZE:
                    px[ay + dy][ax + dx] = WHITE
    # play triangle
    for y in range(SIZE):
        for x in range(SIZE):
            if 27 <= x <= 40 and abs(y - cy) <= (x - 27) * 0.62 + 1:
                px[y][x] = WHITE
    return px


def write_icons(directory: Path) -> tuple[Path, Path]:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    png = _png_bytes(_draw())
    png_path = directory / "convertarr.png"
    png_path.write_bytes(png)
    ico_path = directory / "convertarr.ico"
    # ICO container with a single PNG image (Vista+).
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", SIZE, SIZE, 0, 0, 1, 32, len(png), len(header) + 16)
    ico_path.write_bytes(header + entry + png)
    return png_path, ico_path
