# Copyright (C) 2026 Inkmirage (Endleaf render worker modifications)
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ENDLEAF-R89 image bake check: crop one diagram fixture to svg and png.

Usage: bake_picture_check.py FIXTURE.pdf WORKDIR. Exits non-zero (failing the
image build) when either image is missing, empty, not an image, or still the
size of a full paper page (A4 595 by 842 pt, or its 150 dpi raster).
"""

import re
import struct
import subprocess
import sys
from pathlib import Path

from colophon.pictures import PNG_SIGNATURE, convert_picture

A4_PT = (595.0, 842.0)
A4_PX_150 = (1240, 1754)


def run(argv):
    return subprocess.run(argv, capture_output=True, check=True).stdout.decode("utf-8", "replace")


def read_and_remove(path):
    data = Path(path).read_bytes()
    Path(path).unlink()
    return data


def near(size, page, slack):
    return abs(size[0] - page[0]) <= slack and abs(size[1] - page[1]) <= slack


def main(pdf, workdir):
    svg, message = convert_picture(pdf, "svg", None, run, read_and_remove, workdir)
    assert message is None, message
    png, message = convert_picture(pdf, "png", 150, run, read_and_remove, workdir)
    assert message is None, message
    assert svg and b"<svg" in svg[:2048], "svg is missing, empty or not an svg"
    assert png and png.startswith(PNG_SIGNATURE), "png is missing, empty or not a png"
    root = re.search(rb"<svg\b[^>]*>", svg).group(0).decode()
    width = float(re.search(r'\swidth="([0-9.]+)pt"', root).group(1))
    height = float(re.search(r'\sheight="([0-9.]+)pt"', root).group(1))
    assert not near((width, height), A4_PT, 4), "svg is still a full paper page"
    assert width < A4_PT[0] and height < A4_PT[1], "svg is not smaller than a paper page"
    px = struct.unpack(">II", png[16:24])
    assert not near(px, A4_PX_150, 8), "png is still a full paper page"
    assert px[0] < A4_PX_150[0] and px[1] < A4_PX_150[1], "png is not smaller than a paper page"
    assert png[25] == 6, "png is not RGBA (transparent)"
    print(f"picture bake ok: svg {width}x{height} pt, png {px[0]}x{px[1]} px")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
