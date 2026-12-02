# Copyright (C) 2026 Inkmirage (Endleaf render worker modifications)
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ENDLEAF-R89. One cropped svg or png diagram from the compiled PDF (worker half)."""

import json
import re
import shutil
import struct
import subprocess
import zlib
from pathlib import Path
from xml.etree import ElementTree

import pytest

import colophon.sandbox_render as sandbox_render
from colophon import limits
from colophon.enums import JobRejected, job_payload, parse_job
from colophon.limits import CROP_MARGIN_PT, PICTURE_MAX_PIXELS
from colophon.pictures import (
    PictureError,
    convert_picture,
    crop_box_pt,
    crop_pixels,
    decode_png,
    ink_box,
    parse_pdfinfo,
    rewrite_svg,
)
from colophon.render_plan import build_render_plan
from colophon.runner import Outcome
from tests.colophon.conftest import valid_body

_ROOT = Path(__file__).resolve().parents[2]
_POPPLER = shutil.which("pdftocairo") is not None and shutil.which("pdfinfo") is not None
needs_poppler = pytest.mark.skipif(not _POPPLER, reason="poppler not installed")

_A4 = (595.276, 841.89)
DIAGRAM_KINDS = (
    "pidcircuit circuits plots chemistry gantt floorplan sysml tikzcd forest automata mindmap tikztiming bytefield"
).split()
REFUSED_KINDS = ("fulldoc", "document-shell")


def _out():
    return build_render_plan(parse_job(valid_body(templateId="plots"))).output_path


_LABEL = {"widthMm": 89.8, "heightMm": 29.0, "marginXMm": 2.0, "marginYMm": 2.0}


def make_pdf(pages, size=_A4):
    """A valid PDF with one page per content-stream string in ``pages``."""
    n = len(pages)
    objects = ["<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{3 + i} 0 R" for i in range(n))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>")
    for i in range(n):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {size[0]} {size[1]}] "
            f"/Contents {3 + n + i} 0 R >>"
        )
    for stream in pages:
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


# A black 100 x 50 pt box, lower-left at (200, 600) in PDF space. In top-left
# space it spans x 200..300 and y 191.89..241.89 on an A4 page.
BOX_STREAM = "0 0 0 rg 200 600 100 50 re f"
BLANK_STREAM = "q Q"


def _png(width, height, rows, colour=2, filters=None):
    """Encode ``rows`` (list of raw pixel bytes) as a PNG with the given scanline filters."""
    channels = 3 if colour == 2 else 4
    stride = width * channels
    raw, prior = b"", bytes(stride)
    for y, row in enumerate(rows):
        kind = (filters or [0])[y % len(filters or [0])]
        if kind == 0:
            raw += b"\x00" + bytes(row)
            prior = row
            continue
        out = bytearray()
        for i in range(stride):
            left = row[i - channels] if i >= channels else 0
            up = prior[i]
            upleft = prior[i - channels] if i >= channels else 0
            if kind == 0:
                predictor = 0
            elif kind == 1:
                predictor = left
            elif kind == 2:
                predictor = up
            elif kind == 3:
                predictor = (left + up) >> 1
            else:
                p = left + up - upleft
                pa, pb, pc = abs(p - left), abs(p - up), abs(p - upleft)
                predictor = left if pa <= pb and pa <= pc else (up if pb <= pc else upleft)
            out.append((row[i] - predictor) & 255)
        raw += bytes([kind]) + bytes(out)
        prior = row

    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, colour, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    )


def _png_size(data):
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    return struct.unpack(">II", data[16:24])


def _png_colour_type(data):
    return data[25]


def _white_canvas(width, height, channels=3):
    return [bytearray(b"\xff" * (width * channels)) for _ in range(height)]


def _paint(rows, x0, y0, x1, y1, pixel):
    for y in range(y0, y1):
        for x in range(x0, x1):
            rows[y][x * len(pixel) : (x + 1) * len(pixel)] = pixel


# ---- parse_job / job_payload ----------------------------------------------------


@pytest.mark.parametrize("fmt", ["svg", "png"])
@pytest.mark.parametrize("template", DIAGRAM_KINDS)
def test_svg_and_png_accepted_for_the_thirteen_diagram_kinds(fmt, template):
    job = parse_job(valid_body(outputFormat=fmt, templateId=template))
    assert job.makes_pdf is True
    assert job.content_type == ("image/svg+xml" if fmt == "svg" else "image/png")
    assert job.dpi == (150 if fmt == "png" else None)


@pytest.mark.parametrize("fmt", ["svg", "png"])
@pytest.mark.parametrize("template", REFUSED_KINDS)
def test_svg_and_png_refused_for_fulldoc_and_document_shell(fmt, template):
    with pytest.raises(JobRejected) as caught:
        parse_job(valid_body(outputFormat=fmt, templateId=template))
    assert caught.value.reason == "outputFormat"


@pytest.mark.parametrize("fmt", ["svg", "png"])
def test_stocklabel_svg_and_png_refused(fmt):
    with pytest.raises(JobRejected) as caught:
        parse_job(valid_body(outputFormat=fmt, templateId="stocklabel", labelSize=_LABEL))
    assert caught.value.reason == "outputFormat"


@pytest.mark.parametrize("template", REFUSED_KINDS + ("stocklabel",))
def test_pdf_still_accepted_for_the_refused_kinds(template):
    extra = {"labelSize": _LABEL} if template == "stocklabel" else {}
    assert parse_job(valid_body(outputFormat="pdf", templateId=template, **extra)).makes_pdf is True


def test_html_and_docx_are_not_picture_paths():
    for fmt in ("html", "docx"):
        assert parse_job(valid_body(outputFormat=fmt)).makes_pdf is False
        assert parse_job(valid_body(outputFormat=fmt)).dpi is None
    assert parse_job(valid_body()).makes_pdf is True


@pytest.mark.parametrize("dpi", [72, 150, 300])
def test_png_dpi_in_range(dpi):
    assert parse_job(valid_body(outputFormat="png", templateId="plots", dpi=dpi)).dpi == dpi


@pytest.mark.parametrize("dpi", [71, 301, 0, -1, 150.0, 150.5, "150", True, False, [150]])
def test_png_dpi_refused(dpi):
    with pytest.raises(JobRejected) as caught:
        parse_job(valid_body(outputFormat="png", templateId="plots", dpi=dpi))
    assert caught.value.reason == "dpi"


@pytest.mark.parametrize("fmt", ["svg", "pdf", "html", "docx"])
def test_dpi_refused_without_png(fmt):
    with pytest.raises(JobRejected) as caught:
        parse_job(valid_body(outputFormat=fmt, templateId="plots", dpi=150))
    assert caught.value.reason == "dpi"


@pytest.mark.parametrize(
    "overrides",
    [
        {"outputFormat": "svg", "templateId": "plots"},
        {"outputFormat": "png", "templateId": "circuits"},
        {"outputFormat": "png", "templateId": "sysml", "dpi": 96},
        {"outputFormat": "svg", "templateId": "sysml", "pageSize": "a3", "orientation": "landscape"},
        {"outputFormat": "pdf"},
    ],
)
def test_job_payload_round_trips_format_and_dpi(overrides):
    job = parse_job(valid_body(**overrides))
    wire = job_payload(job)
    assert ("dpi" in wire) == (job.output_format == "png")
    assert parse_job(wire) == job


def test_pdf_payload_is_unchanged_by_r89():
    wire = job_payload(parse_job(valid_body()))
    assert set(wire) == {"body", "templateId", "outputFormat", "lane", "pageSize"}


def test_page_cap_constant_is_gone_and_margin_is_two_points():
    assert not hasattr(limits, "PICTURE_MAX_PAGES")
    assert CROP_MARGIN_PT == 2
    assert PICTURE_MAX_PIXELS == 20_000_000


# ---- render plan ------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["svg", "png"])
@pytest.mark.parametrize("template", ["plots", "sysml", "floorplan"])
def test_plan_for_picture_is_the_pdf_plan(fmt, template):
    pdf = build_render_plan(parse_job(valid_body(outputFormat="pdf", templateId=template)))
    pic = build_render_plan(parse_job(valid_body(outputFormat=fmt, templateId=template)))
    assert pic == pdf
    assert pic.output_path.endswith(".pdf")


# ---- PNG decode -------------------------------------------------------------------


@pytest.mark.parametrize("filters", [[0], [1], [2], [3], [4], [0, 1, 2, 3, 4]])
@pytest.mark.parametrize("colour", [2, 6])
def test_decode_png_handles_every_filter_and_colour_type(filters, colour):
    channels = 3 if colour == 2 else 4
    rows = [bytes((x * 7 + y * 13 + c * 29) & 255 for x in range(5) for c in range(channels)) for y in range(5)]
    width, height, got_channels, decoded = decode_png(_png(5, 5, rows, colour, filters))
    assert (width, height, got_channels) == (5, 5, channels)
    assert decoded == rows


def test_decode_png_refuses_other_formats():
    with pytest.raises(PictureError):
        decode_png(b"not a png")
    gray = _png(2, 2, [b"\x00\x00\x00" * 2] * 2)
    bad = gray[:25] + b"\x00" + gray[26:]  # colour type 0
    with pytest.raises(PictureError):
        decode_png(bad)


@pytest.mark.parametrize("filters", [[0], [4], [1, 3]])
def test_ink_box_finds_the_non_white_pixels(filters):
    rows = _white_canvas(40, 30)
    _paint(rows, 10, 5, 25, 12, b"\x00\x00\x00")
    _paint(rows, 3, 20, 4, 21, b"\xfa\xff\xff")  # R=250 counts as ink
    _paint(rows, 30, 2, 31, 3, b"\xfb\xfb\xfb")  # 251 is background
    box = ink_box(_png(40, 30, [bytes(r) for r in rows], 2, filters))
    assert box == (3, 5, 25, 21)


def test_ink_box_rgba_ignores_transparent_pixels():
    rows = _white_canvas(10, 10, 4)
    _paint(rows, 0, 0, 10, 10, b"\x00\x00\x00\x00")  # transparent black: not ink
    _paint(rows, 2, 3, 4, 5, b"\x00\x00\x00\xff")
    assert ink_box(_png(10, 10, [bytes(r) for r in rows], 6, [4])) == (2, 3, 4, 5)


def test_ink_box_blank_is_none():
    rows = _white_canvas(8, 8)
    assert ink_box(_png(8, 8, [bytes(r) for r in rows])) is None


# ---- crop math --------------------------------------------------------------------


def test_crop_box_adds_two_points_and_converts_px_to_pt_at_150():
    # 150 dpi: 150 px = 72 pt.
    x, y, w, h = crop_box_pt((150, 300, 450, 600), (595.0, 842.0))
    assert (x, y) == pytest.approx((72 - 2, 144 - 2))
    assert x + w == pytest.approx(216 + 2)
    assert (w, h) == pytest.approx((144 + 4, 144 + 4))


def test_crop_box_clamps_to_the_page():
    x, y, w, h = crop_box_pt((0, 0, 1000, 1000), (100.0, 200.0))
    assert (x, y) == (0.0, 0.0)
    assert (w, h) == pytest.approx((100.0, 200.0))
    x, y, w, h = crop_box_pt((1, 1, 2, 2), (100.0, 200.0))
    assert (x, y) == (0.0, 0.0)


def test_crop_pixels_round_to_nearest_with_a_floor_of_one():
    assert crop_pixels((10.0, 20.0, 72.0, 36.0), 144) == (20, 40, 144, 72)
    assert crop_pixels((0, 0, 0.1, 0.1), 72)[2:] == (1, 1)


def test_rewrite_svg_sets_pt_size_view_box_and_overflow():
    svg = (
        '<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg" width="595pt" '
        'height="842pt" viewBox="0 0 595 842" version="1.1">\n<g/></svg>\n'
    )
    out = rewrite_svg(svg, (198.0, 189.89, 104.0, 54.0))
    root = ElementTree.fromstring(out)
    assert root.get("width") == "104pt" and root.get("height") == "54pt"
    assert root.get("viewBox") == "198 189.89 104 54"
    assert root.get("overflow") == "hidden"
    assert "595" not in out and "842" not in out
    assert root.get("version") == "1.1"


# ---- pdfinfo parsing and caps (injected runner) -------------------------------------


def _info(pages, size=_A4):
    return f"Pages:           {pages}\nPage    1 size: {size[0]} x {size[1]} pts (A4)\n"


def test_parse_pdfinfo():
    assert parse_pdfinfo(_info(1)) == (1, _A4)
    assert parse_pdfinfo("Pages: 2\nPage size: 10 x 20 pts\n") == (2, (10.0, 20.0))
    with pytest.raises(PictureError):
        parse_pdfinfo("nothing")


class FakeTools:
    """Injected runner and file reader, with a canned probe raster."""

    def __init__(self, pages=1, probe=None, size=_A4):
        self.pages, self.size = pages, size
        self.probe = probe
        self.calls, self.files = [], {}

    def run(self, argv):
        self.calls.append(argv)
        if argv[0] == "pdfinfo":
            return _info(self.pages, self.size)
        if "-svg" in argv:
            self.files[argv[-1]] = (
                b'<svg xmlns="http://www.w3.org/2000/svg" width="595pt" height="842pt" '
                b'viewBox="0 0 595 842"><path d="M0 0"/></svg>'
            )
        elif "-transp" in argv:
            self.files[argv[-1] + ".png"] = _png(1, 1, [b"\x00\x00\x00\x00"], 6)
        else:
            self.files[argv[-1] + ".png"] = self.probe
        return ""

    def read(self, path):
        return self.files.pop(path)


def _probe_with_box(x0, y0, x1, y1, width=1240, height=1754):
    rows = _white_canvas(width, height)
    _paint(rows, x0, y0, x1, y1, b"\x00\x00\x00")
    return _png(width, height, [bytes(r) for r in rows], 2, [0, 1, 2, 3, 4] if width < 2000 else [0])


def test_png_conversion_passes_the_crop_flags_and_transp():
    tools = FakeTools(probe=_probe_with_box(300, 400, 600, 500))
    data, message = convert_picture("/tmp/out.pdf", "png", 150, tools.run, tools.read)
    assert message is None and data.startswith(b"\x89PNG")
    argv = tools.calls[-1]
    assert argv[0] == "pdftocairo" and "-transp" in argv and "-singlefile" in argv
    flag = lambda name: int(argv[argv.index(name) + 1])
    # 300 px at 150 dpi is 144 pt; the margin is 2 pt = 4.17 px, so x = 296, w = 308.
    assert (flag("-x"), flag("-y"), flag("-W"), flag("-H")) == (296, 396, 308, 108)
    assert flag("-r") == 150
    probe = tools.calls[1]
    assert probe[probe.index("-r") + 1] == "150" and "-transp" not in probe
    assert tools.files == {}


def test_png_crop_scales_with_the_asked_dpi():
    tools = FakeTools(probe=_probe_with_box(300, 400, 600, 500))
    convert_picture("/tmp/out.pdf", "png", 300, tools.run, tools.read)
    argv = tools.calls[-1]
    assert int(argv[argv.index("-W") + 1]) == 617


def test_svg_conversion_rewrites_the_root_to_the_crop():
    tools = FakeTools(probe=_probe_with_box(300, 400, 600, 500))
    data, message = convert_picture("/tmp/out.pdf", "svg", None, tools.run, tools.read)
    assert message is None
    root = ElementTree.fromstring(data.decode())
    pt = 72 / 150
    assert float(root.get("width")[:-2]) == pytest.approx(300 * pt + 4, abs=0.01)
    assert float(root.get("height")[:-2]) == pytest.approx(100 * pt + 4, abs=0.01)
    vx, vy, vw, vh = (float(v) for v in root.get("viewBox").split())
    assert (vx, vy) == pytest.approx((300 * pt - 2, 400 * pt - 2), abs=0.01)
    assert root.get("overflow") == "hidden"
    argv = tools.calls[-1]
    assert "-x" not in argv and "-W" not in argv


@pytest.mark.parametrize("fmt,dpi", [("svg", None), ("png", 150)])
@pytest.mark.parametrize("pages", [2, 3, 9, 0])
def test_more_or_fewer_than_one_page_is_the_exact_cap_message_and_converts_nothing(fmt, dpi, pages):
    tools = FakeTools(pages=pages, probe=_probe_with_box(1, 1, 5, 5))
    data, message = convert_picture("/tmp/out.pdf", fmt, dpi, tools.run, tools.read)
    assert data is None
    assert message == (
        f"svg and png export one diagram; this render has {pages} pages. Fix: send outputFormat pdf."
    )
    assert [c[0] for c in tools.calls] == ["pdfinfo"]


@pytest.mark.parametrize("fmt,dpi", [("svg", None), ("png", 150)])
def test_blank_page_is_the_exact_no_ink_message(fmt, dpi):
    rows = _white_canvas(1240, 1754)
    tools = FakeTools(probe=_png(1240, 1754, [bytes(r) for r in rows]))
    data, message = convert_picture("/tmp/out.pdf", fmt, dpi, tools.run, tools.read)
    assert data is None
    assert message == (
        "svg and png export a drawn diagram; this render has no ink. "
        "Fix: send a diagram body, or send outputFormat pdf."
    )
    assert all("-transp" not in c and "-svg" not in c for c in tools.calls)


def test_pixel_cap_uses_the_cropped_size_not_the_page():
    big = (1200.0, 1200.0)  # pt; at 300 dpi the page is 5000 px square = 25 Mpx
    small = FakeTools(probe=_probe_with_box(10, 10, 30, 30, 2500, 2500), size=big)
    data, message = convert_picture("/tmp/out.pdf", "png", 300, small.run, small.read)
    assert message is None  # tiny crop of a page that alone is over the cap
    wide = FakeTools(probe=_png(2500, 2500, [b"\x00" * 7500] * 2500), size=big)
    data, message = convert_picture("/tmp/out.pdf", "png", 300, wide.run, wide.read)
    assert data is None
    assert message == (
        "the cropped diagram is 5000 by 5000 px at 300 dpi, over the 20 million pixel cap. "
        "Fix: send a lower dpi."
    )
    assert all("-transp" not in c for c in wide.calls)
    lower = FakeTools(probe=_png(2500, 2500, [b"\x00" * 7500] * 2500), size=big)
    assert convert_picture("/tmp/out.pdf", "png", 150, lower.run, lower.read)[1] is None


def test_pixel_cap_is_not_applied_to_svg():
    big = (1200.0, 1200.0)
    tools = FakeTools(probe=_png(2500, 2500, [b"\x00" * 7500] * 2500), size=big)
    data, message = convert_picture("/tmp/out.pdf", "svg", None, tools.run, tools.read)
    assert message is None and data.startswith(b"<svg")


def test_non_image_tool_output_is_an_error():
    class Bad(FakeTools):
        def run(self, argv):
            out = super().run(argv)
            if "-transp" in argv:
                self.files[argv[-1] + ".png"] = b"junk"
            return out

    tools = Bad(probe=_probe_with_box(5, 5, 10, 10))
    with pytest.raises(PictureError):
        convert_picture("/tmp/out.pdf", "png", 150, tools.run, tools.read)


# ---- real poppler ---------------------------------------------------------------------


def _real_tools(pdf_path):
    def run(argv):
        return subprocess.run(argv, capture_output=True, check=True).stdout.decode("utf-8", "replace")

    def read(path):
        p = Path(path)
        data = p.read_bytes()
        p.unlink()
        return data

    return run, read


def _real(fmt, tmp_path, stream=BOX_STREAM, dpi=None, pages=None):
    pdf = tmp_path / "d.pdf"
    pdf.write_bytes(make_pdf(pages or [stream]))
    run, read = _real_tools(pdf)
    return convert_picture(str(pdf), fmt, dpi, run, read, workdir=str(tmp_path))


@needs_poppler
def test_real_svg_is_cropped_clean_and_not_paper_sized(tmp_path):
    data, message = _real("svg", tmp_path)
    assert message is None
    text = data.decode()
    root = ElementTree.fromstring(text)
    assert root.tag.endswith("svg")
    w, h = float(root.get("width")[:-2]), float(root.get("height")[:-2])
    assert (w, h) == pytest.approx((104.0, 54.0), abs=0.6)
    assert not (abs(w - 595) < 2 and abs(h - 842) < 2)
    vx, vy, vw, vh = (float(v) for v in root.get("viewBox").split())
    assert (vx, vy) == pytest.approx((198.0, 189.9), abs=0.6)
    assert (vw, vh) == pytest.approx((w, h))
    assert root.get("overflow") == "hidden"
    for banned in ("<script", 'href="http', "xlink:href=\"http", "font-family", "@font-face", "<font"):
        assert banned not in text
    assert not list(tmp_path.glob("picture-*"))


@needs_poppler
@pytest.mark.parametrize("dpi", [72, 150, 300])
def test_real_png_is_cropped_transparent_and_follows_dpi(tmp_path, dpi):
    data, message = _real("png", tmp_path, dpi=dpi)
    assert message is None
    width, height = _png_size(data)
    assert (width, height) == pytest.approx((104 * dpi / 72, 54 * dpi / 72), abs=2)
    assert (width, height) != (round(595 * dpi / 72), round(842 * dpi / 72))
    assert _png_colour_type(data) == 6
    _, _, _, rows = decode_png(data)
    corner = rows[0][:4]
    assert corner[3] == 0  # transparent margin
    centre = rows[height // 2][(width // 2) * 4 : (width // 2) * 4 + 4]
    assert centre[3] == 255 and centre[:3] == b"\x00\x00\x00"
    assert not list(tmp_path.glob("picture-*"))


@needs_poppler
def test_real_png_ink_touches_the_cropped_edges_within_margin(tmp_path):
    data, _ = _real("png", tmp_path, dpi=150)
    _, _, _, rows = decode_png(data)
    # With the margin removed, the ink box is within ~margin of every edge.
    box = ink_box_rgba(rows)
    margin_px = 2 * 150 / 72
    assert box[0] == pytest.approx(margin_px, abs=2) and box[1] == pytest.approx(margin_px, abs=2)


def ink_box_rgba(rows):
    xs, ys = [], []
    for y, row in enumerate(rows):
        for x in range(0, len(row), 4):
            if row[x + 3]:
                xs.append(x // 4)
                ys.append(y)
    return min(xs), min(ys), max(xs), max(ys)


@needs_poppler
@pytest.mark.parametrize("fmt,dpi", [("svg", None), ("png", 150)])
def test_real_two_pages_and_blank_page_are_cap(tmp_path, fmt, dpi):
    data, message = _real(fmt, tmp_path, dpi=dpi, pages=[BOX_STREAM, BOX_STREAM])
    assert data is None
    assert message == "svg and png export one diagram; this render has 2 pages. Fix: send outputFormat pdf."
    data, message = _real(fmt, tmp_path, dpi=dpi, stream=BLANK_STREAM)
    assert data is None and "has no ink" in message


# ---- sandbox path -------------------------------------------------------------------------


def _drive(monkeypatch, capsysbinary, pdf, fmt, fake=None, **extra):
    """Run render_to_stdout with the compile replaced by a canned PDF."""
    real = subprocess.run
    job = parse_job(valid_body(outputFormat=fmt, templateId="plots", body="Hello", **extra))
    out_path = Path(build_render_plan(job).output_path)

    def run(command):
        if command[0] in ("pdfinfo", "pdftocairo"):
            return real(command, capture_output=True, check=True).stdout
        out_path.write_bytes(pdf)
        return b""

    monkeypatch.setattr(sandbox_render, "_run", fake or run)
    # The wrapper templates live in the image; this box has no copy.
    monkeypatch.setattr(sandbox_render, "_wrap_tex", lambda *a, **k: ("\\relax", 1))
    monkeypatch.setattr(sandbox_render, "check_pdfcheck_binary", lambda: None, raising=False)
    monkeypatch.setattr(sandbox_render, "_pdf_layout_check", lambda *a, **k: None)
    payload = job_payload(parse_job(valid_body(outputFormat=fmt, templateId="plots", body="Hello", **extra)))
    code = sandbox_render.render_to_stdout(json.dumps(payload).encode())
    captured = capsysbinary.readouterr()
    return code, captured


@needs_poppler
def test_sandbox_returns_one_cropped_svg_not_a_zip(monkeypatch, capsysbinary):
    code, captured = _drive(monkeypatch, capsysbinary, make_pdf([BOX_STREAM]), "svg")
    assert code == 0
    assert not captured.out.startswith(b"PK")
    root = ElementTree.fromstring(captured.out.decode())
    assert float(root.get("width")[:-2]) < 200
    assert not list(Path("/tmp").glob("picture-*"))


@needs_poppler
def test_sandbox_returns_one_cropped_transparent_png(monkeypatch, capsysbinary):
    code, captured = _drive(monkeypatch, capsysbinary, make_pdf([BOX_STREAM]), "png", dpi=100)
    assert code == 0
    width, height = _png_size(captured.out)
    assert width < 200 and height < 120
    assert _png_colour_type(captured.out) == 6
    assert not list(Path("/tmp").glob("picture-*"))


@needs_poppler
@pytest.mark.parametrize("fmt", ["svg", "png"])
def test_sandbox_two_pages_is_cap_with_the_typed_line(monkeypatch, capsysbinary, fmt):
    code, captured = _drive(monkeypatch, capsysbinary, make_pdf([BOX_STREAM, BOX_STREAM]), fmt)
    assert code == 11
    assert captured.out == b""
    err = captured.err.decode()
    assert "ENDLEAF_STATUS cap" in err
    assert "svg and png export one diagram; this render has 2 pages. Fix: send outputFormat pdf." in err
    assert not list(Path("/tmp").glob("picture-*"))


@needs_poppler
def test_sandbox_blank_page_is_cap_with_the_typed_line(monkeypatch, capsysbinary):
    code, captured = _drive(monkeypatch, capsysbinary, make_pdf([BLANK_STREAM]), "png")
    assert code == 11
    assert "svg and png export a drawn diagram; this render has no ink." in captured.err.decode()


def test_sandbox_with_a_fake_runner_cleans_up_and_returns_the_image(monkeypatch, capsysbinary):
    state = {"png": _probe_with_box(100, 100, 200, 200)}

    def run(command):
        if command[0] == "pdfinfo":
            return _info(1).encode()
        if command[0] == "pdftocairo":
            if "-transp" in command:
                Path(command[-1] + ".png").write_bytes(_png(2, 2, [b"\x00" * 8] * 2, 6))
            else:
                Path(command[-1] + ".png").write_bytes(state["png"])
            return b""
        Path(_out()).write_bytes(b"%PDF-1.4")
        return b""

    code, captured = _drive(monkeypatch, capsysbinary, b"", "png", fake=run)
    assert code == 0
    assert _png_size(captured.out) == (2, 2)
    assert not list(Path("/tmp").glob("picture-*"))


def test_pdf_job_is_unchanged_and_never_touches_poppler(monkeypatch, capsysbinary):
    seen = []

    def run(command):
        seen.append(command[0])
        Path(_out()).write_bytes(b"%PDF-1.4 plain")
        return b""

    code, captured = _drive(monkeypatch, capsysbinary, b"", "pdf", fake=run)
    assert code == 0
    assert captured.out == b"%PDF-1.4 plain"
    assert "pdfinfo" not in seen and "pdftocairo" not in seen


# ---- HTTP: content type ---------------------------------------------------------------------


def test_picture_job_returns_the_image_content_type(client, auth, runner):
    body = valid_body(outputFormat="svg", templateId="plots")
    runner.outcome = Outcome(kind="ok", body=b"<svg/>", content_type=parse_job(body).content_type)
    response = client.post("/v1/jobs", json=body, headers=auth)
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("image/svg+xml")
    body = valid_body(outputFormat="png", templateId="plots", dpi=96)
    runner.outcome = Outcome(kind="ok", body=b"\x89PNG", content_type=parse_job(body).content_type)
    response = client.post("/v1/jobs", json=body, headers=auth)
    assert response.headers["Content-Type"].startswith("image/png")
    assert runner.calls[1].dpi == 96


def test_http_refuses_dpi_with_svg_and_fulldoc_picture(client, auth, runner):
    response = client.post("/v1/jobs", json=valid_body(outputFormat="svg", templateId="plots", dpi=96), headers=auth)
    assert response.status_code == 400 and response.get_json()["field"] == "dpi"
    for template in REFUSED_KINDS:
        response = client.post("/v1/jobs", json=valid_body(outputFormat="png", templateId=template), headers=auth)
        assert response.status_code == 400 and response.get_json()["field"] == "outputFormat"
    assert runner.calls == []


# ---- image and package set ---------------------------------------------------------------------


def _dockerfile():
    return (_ROOT / "container/Dockerfile.endleaf").read_text(encoding="utf-8")


def test_dockerfile_keeps_poppler_and_bakes_cropped_pictures():
    text = _dockerfile()
    assert "apt-get install -y --no-install-recommends poppler-utils" in text
    purge = [line for line in text.splitlines() if "apt-get purge" in line]
    assert purge and all("poppler" not in line for line in purge)
    assert "bake_picture_check.py floorplan-two-room.pdf" in text
    assert "COPY container/bake_picture_check.py" in text
    assert "pdftocairo -svg" not in text  # the bake goes through the worker's own crop
    assert "application/zip" not in text and "page-001" not in text


def test_dockerfile_adds_no_other_package():
    installs = [
        line.strip()
        for line in _dockerfile().splitlines()
        if "apt-get install" in line and not line.lstrip().startswith("#")
    ]
    names = " ".join(installs)
    for forbidden in ("librsvg", "rsvg-convert", "imagemagick", "ghostscript", "mupdf", "cairosvg"):
        assert forbidden not in names
    assert "poppler-utils" in names


def test_package_set_is_untouched():
    from colophon.revision import package_set, package_set_hash

    assert package_set_hash(package_set()) == "73d55216488d240edccd26168576fcb402ce10794e04a3ef5ee8aec2bb166b98"
    diff = subprocess.run(
        ["git", "diff", "--name-only", "72238e25", "--", "container/package_set.txt"],
        cwd=_ROOT, capture_output=True, text=True,
    )
    if diff.returncode == 0:
        assert diff.stdout.strip() == ""


def _bake_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("bake_picture_check", _ROOT / "container/bake_picture_check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@needs_poppler
def test_bake_check_passes_on_a_diagram_and_fails_on_a_full_page(tmp_path):
    bake = _bake_module()
    good = tmp_path / "good.pdf"
    good.write_bytes(make_pdf([BOX_STREAM]))
    bake.main(str(good), str(tmp_path))
    # Ink to every page edge: the crop is the whole paper page, so the bake must fail.
    full = tmp_path / "full.pdf"
    full.write_bytes(make_pdf(["0 0 0 rg 0 0 595.276 841.89 re f"]))
    with pytest.raises(AssertionError):
        bake.main(str(full), str(tmp_path))
    blank = tmp_path / "blank.pdf"
    blank.write_bytes(make_pdf([BLANK_STREAM]))
    with pytest.raises(AssertionError):
        bake.main(str(blank), str(tmp_path))
