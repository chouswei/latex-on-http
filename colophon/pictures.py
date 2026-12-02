# Copyright (C) 2026 Inkmirage (Endleaf render worker modifications)
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ENDLEAF-R89. svg and png pages from the compiled PDF.

``pdfinfo`` gives the page count and sizes, ``pdftocairo`` converts one page
at a time, and the pages are packed into one zip. The command runner is
injected, so this runs without TeX or poppler in a unit test.
"""

import io
import math
import re
import zipfile

from colophon.limits import PICTURE_MAX_PAGES, PICTURE_MAX_PIXELS

_PAGES = re.compile(r"^Pages:\s+(\d+)\s*$", re.M)
_SIZE = re.compile(r"^Page\s+(\d+)\s+size:\s+([0-9.]+)\s+x\s+([0-9.]+)\s+pts", re.M)


class PictureError(Exception):
    """A conversion that failed: tool missing, empty output or unreadable PDF."""


def parse_pdfinfo(text):
    """``(pages, {page: (width_pt, height_pt)})`` from ``pdfinfo -f 1 -l N`` text."""
    found = _PAGES.search(text or "")
    if found is None:
        raise PictureError("pdfinfo did not report Pages")
    sizes = {int(n): (float(w), float(h)) for n, w, h in _SIZE.findall(text)}
    return int(found.group(1)), sizes


def page_pixels(size_pt, dpi):
    """Integer ``(width, height)`` in pixels at ``dpi`` for a page of ``size_pt`` points."""
    return tuple(max(1, math.ceil(round(v * dpi / 72, 3))) for v in size_pt)


def page_cap_message(pages):
    return (
        f"svg and png return at most {PICTURE_MAX_PAGES} pages; this document has {pages} pages. "
        "Fix: send outputFormat pdf, or render a shorter document."
    )


def pixel_cap_message(page, width, height, dpi):
    return (
        f"page {page} is {width} by {height} px at {dpi} dpi, over the 20 million pixel cap. "
        "Fix: send a lower dpi."
    )


def check_caps(pages, sizes, output_format, dpi):
    """The cap message for this document, or ``None`` when it may be converted."""
    if pages > PICTURE_MAX_PAGES:
        return page_cap_message(pages)
    if output_format == "png":
        for page in range(1, pages + 1):
            if page not in sizes:
                raise PictureError("pdfinfo did not report a page size")
            width, height = page_pixels(sizes[page], dpi)
            if width * height > PICTURE_MAX_PIXELS:
                return pixel_cap_message(page, width, height, dpi)
    return None


def entry_name(page, output_format):
    return f"page-{page:03d}.{output_format}"


def convert_pages(pdf_path, output_format, dpi, run, read_file, workdir="/tmp"):
    """Convert a compiled PDF. Returns ``(zip bytes, None)`` or ``(None, cap message)``.

    ``run(argv)`` returns the tool's stdout text and raises on a failed
    command. ``read_file(path)`` returns the bytes of a written page and
    removes the file. Nothing is converted for a refused document.
    """
    info = run(["pdfinfo", "-f", "1", "-l", str(PICTURE_MAX_PAGES), pdf_path])
    pages, sizes = parse_pdfinfo(info)
    message = check_caps(pages, sizes, output_format, dpi)
    if message is not None:
        return None, message
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for page in range(1, pages + 1):
            name = entry_name(page, output_format)
            stem = f"{workdir}/picture-{page:03d}"
            if output_format == "svg":
                argv = ["pdftocairo", "-svg", "-f", str(page), "-l", str(page), pdf_path, f"{stem}.svg"]
            else:
                argv = [
                    "pdftocairo", "-png", "-r", str(dpi), "-singlefile",
                    "-f", str(page), "-l", str(page), pdf_path, stem,
                ]
            run(argv)
            data = read_file(f"{stem}.{output_format}")
            if not data or not _looks_like(output_format, data):
                raise PictureError(f"pdftocairo wrote no {output_format} for page {page}")
            archive.writestr(zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0)), data, zipfile.ZIP_DEFLATED)
    return buffer.getvalue(), None


def _looks_like(output_format, data):
    if output_format == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    return b"<svg" in data[:2048]
