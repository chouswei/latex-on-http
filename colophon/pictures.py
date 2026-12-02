# Copyright (C) 2026 Inkmirage (Endleaf render worker modifications)
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ENDLEAF-R89. One cropped svg or png diagram from the compiled PDF.

``pdfinfo`` gives the page count and page size. A 150 dpi raster probe finds the
ink box, which gets a fixed margin and is clamped to the page. ``pdftocairo``
then writes the crop: png through its crop flags, svg by rewriting the root
width, height and viewBox. The command runner is injected, so this runs
without TeX or poppler in a unit test.
"""

import math
import re
import zlib

from colophon.limits import CROP_MARGIN_PT, PICTURE_MAX_PIXELS

PROBE_DPI = 150
# A pixel is ink when any of R, G, B is at or below this.
INK_THRESHOLD = 250
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_PAGES = re.compile(r"^Pages:\s+(\d+)\s*$", re.M)
_SIZE = re.compile(r"^Page(?:\s+\d+)?\s+size:\s+([0-9.]+)\s+x\s+([0-9.]+)\s+pts", re.M)
_SVG_TAG = re.compile(r"<svg\b[^>]*>", re.S)
_SVG_DROP = re.compile(r"""\s(?:width|height|viewBox|overflow)\s*=\s*(?:"[^"]*"|'[^']*')""")


class PictureError(Exception):
    """A conversion that failed: tool missing, empty output or unreadable PDF."""


def parse_pdfinfo(text):
    """``(pages, (width_pt, height_pt) or None)`` from ``pdfinfo -f 1 -l 1`` text."""
    found = _PAGES.search(text or "")
    if found is None:
        raise PictureError("pdfinfo did not report Pages")
    size = _SIZE.search(text)
    return int(found.group(1)), (float(size.group(1)), float(size.group(2))) if size else None


def page_count_message(pages):
    return (
        f"svg and png export one diagram; this render has {pages} pages. "
        "Fix: send outputFormat pdf."
    )


def no_ink_message():
    return (
        "svg and png export a drawn diagram; this render has no ink. "
        "Fix: send a diagram body, or send outputFormat pdf."
    )


def pixel_cap_message(width, height, dpi):
    return (
        f"the cropped diagram is {width} by {height} px at {dpi} dpi, over the 20 million pixel cap. "
        "Fix: send a lower dpi."
    )


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def decode_png(data):
    """``(width, height, channels, rows)`` of an 8-bit RGB or RGBA PNG.

    ``rows`` is a list of unfiltered scanline ``bytes``. All five scanline
    filters are handled. Anything else is a ``PictureError``.
    """
    if not data.startswith(PNG_SIGNATURE):
        raise PictureError("probe is not a png")
    pos, idat, header = len(PNG_SIGNATURE), [], None
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            header = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if header is None or not idat:
        raise PictureError("probe png has no header or data")
    width = int.from_bytes(header[0:4], "big")
    height = int.from_bytes(header[4:8], "big")
    depth, colour, interlace = header[8], header[9], header[12]
    if depth != 8 or colour not in (2, 6) or interlace != 0:
        raise PictureError("probe png is not 8-bit RGB or RGBA")
    channels = 3 if colour == 2 else 4
    stride = width * channels
    raw = zlib.decompress(b"".join(idat))
    if len(raw) != height * (stride + 1):
        raise PictureError("probe png data has the wrong size")
    rows, prior = [], bytes(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind = raw[start]
        line = bytearray(raw[start + 1 : start + 1 + stride])
        if kind == 0:
            pass
        elif kind == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 255
        elif kind == 2:
            for i in range(stride):
                line[i] = (line[i] + prior[i]) & 255
        elif kind == 3:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + prior[i]) >> 1)) & 255
        elif kind == 4:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                upleft = prior[i - channels] if i >= channels else 0
                line[i] = (line[i] + _paeth(left, prior[i], upleft)) & 255
        else:
            raise PictureError("probe png has a bad filter type")
        prior = bytes(line)
        rows.append(prior)
    return width, height, channels, rows


_INK = bytes(1 if v <= INK_THRESHOLD else 0 for v in range(256))
_OPAQUE = bytes(0 if v == 0 else 1 for v in range(256))


def _row_ink(row, channels, width):
    """Int mask, one byte per pixel, nonzero where the pixel is ink."""
    mask = 0
    for c in range(3):
        mask |= int.from_bytes(row[c::channels].translate(_INK), "big")
    if channels == 4:
        mask &= int.from_bytes(row[3::4].translate(_OPAQUE), "big")
    return mask


def ink_box(png_bytes):
    """Pixel box ``(x0, y0, x1, y1)``, ``x1`` and ``y1`` exclusive, or ``None``."""
    width, height, channels, rows = decode_png(png_bytes)
    top = bottom = None
    left, right = width, 0
    for y, row in enumerate(rows):
        mask = _row_ink(row, channels, width)
        if not mask:
            continue
        raw = mask.to_bytes(width, "big")
        first = len(raw) - len(raw.lstrip(b"\x00"))
        last = len(raw.rstrip(b"\x00"))
        if top is None:
            top = y
        bottom = y
        left, right = min(left, first), max(right, last)
    if top is None:
        return None
    return left, top, right, bottom + 1


def crop_box_pt(ink_px, page_pt, probe_dpi=PROBE_DPI, margin=CROP_MARGIN_PT):
    """Crop ``(x, y, w, h)`` in points, origin top-left, margin added, clamped to the page."""
    scale = 72 / probe_dpi
    x0, y0, x1, y1 = (v * scale for v in ink_px)
    x0, y0 = max(0.0, x0 - margin), max(0.0, y0 - margin)
    x1, y1 = min(page_pt[0], x1 + margin), min(page_pt[1], y1 + margin)
    return x0, y0, x1 - x0, y1 - y0


def crop_pixels(box_pt, dpi):
    """Integer ``(x, y, w, h)`` px at ``dpi``, nearest, width and height at least 1."""
    x, y, w, h = box_pt
    k = dpi / 72
    return round(x * k), round(y * k), max(1, round(w * k)), max(1, round(h * k))


def _num(value):
    return f"{value:.3f}".rstrip("0").rstrip(".")


def rewrite_svg(svg, box_pt):
    """Set the root ``<svg>`` width, height and viewBox to the crop, in points."""
    x, y, w, h = box_pt
    found = _SVG_TAG.search(svg)
    if found is None:
        raise PictureError("pdftocairo wrote no svg root")
    tag = _SVG_DROP.sub("", found.group(0))
    tag = tag[:-1].rstrip("/ ") + (
        f' width="{_num(w)}pt" height="{_num(h)}pt"'
        f' viewBox="{_num(x)} {_num(y)} {_num(w)} {_num(h)}" overflow="hidden">'
    )
    return svg[: found.start()] + tag + svg[found.end() :]


def convert_picture(pdf_path, output_format, dpi, run, read_file, workdir="/tmp"):
    """Crop a compiled one-page PDF. Returns ``(image bytes, None)`` or ``(None, cap message)``.

    ``run(argv)`` returns the tool's stdout text and raises on a failed
    command. ``read_file(path)`` returns the bytes of a written file and
    removes it. Nothing is converted for a refused render.
    """
    info = run(["pdfinfo", "-f", "1", "-l", "1", pdf_path])
    pages, size = parse_pdfinfo(info)
    if pages != 1:
        return None, page_count_message(pages)
    if size is None:
        raise PictureError("pdfinfo did not report a page size")
    probe = f"{workdir}/picture-probe"
    run(
        [
            "pdftocairo", "-png", "-r", str(PROBE_DPI), "-singlefile",
            "-f", "1", "-l", "1", pdf_path, probe,
        ]
    )
    ink = ink_box(read_file(f"{probe}.png"))
    if ink is None:
        return None, no_ink_message()
    box = crop_box_pt(ink, size)
    if output_format == "png":
        x, y, w, h = crop_pixels(box, dpi)
        if w * h > PICTURE_MAX_PIXELS:
            return None, pixel_cap_message(w, h, dpi)
        stem = f"{workdir}/picture-out"
        run(
            [
                "pdftocairo", "-png", "-transp", "-r", str(dpi), "-singlefile",
                "-x", str(x), "-y", str(y), "-W", str(w), "-H", str(h),
                "-f", "1", "-l", "1", pdf_path, stem,
            ]
        )
        data = read_file(f"{stem}.png")
        if not data.startswith(PNG_SIGNATURE):
            raise PictureError("pdftocairo wrote no png")
        return data, None
    path = f"{workdir}/picture-out.svg"
    run(["pdftocairo", "-svg", "-f", "1", "-l", "1", pdf_path, path])
    text = read_file(path).decode("utf-8", "replace")
    if "<svg" not in text[:2048]:
        raise PictureError("pdftocairo wrote no svg")
    return rewrite_svg(text, box).encode("utf-8"), None
