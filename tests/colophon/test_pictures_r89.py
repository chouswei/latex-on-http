# Copyright (C) 2026 Inkmirage (Endleaf render worker modifications)
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ENDLEAF-R89. svg and png pages from the compiled PDF (worker half)."""

import io
import re
import shutil
import struct
import subprocess
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest

import colophon.sandbox_render as sandbox_render
from colophon.enums import JobRejected, job_payload, parse_job
from colophon.limits import PICTURE_MAX_PAGES, PICTURE_MAX_PIXELS
from colophon.pictures import (
    PictureError,
    check_caps,
    convert_pages,
    page_pixels,
    parse_pdfinfo,
)
from colophon.render_plan import build_render_plan
from colophon.runner import Outcome
from tests.colophon.conftest import valid_body

_ROOT = Path(__file__).resolve().parents[2]
_POPPLER = shutil.which("pdftocairo") is not None and shutil.which("pdfinfo") is not None
needs_poppler = pytest.mark.skipif(not _POPPLER, reason="poppler not installed")

_A4 = (595.276, 841.89)


def make_pdf(sizes):
    """A small valid PDF with one page per ``(w, h)``, each with a line of text."""
    objects = []
    n = len(sizes)
    kids = " ".join(f"{3 + i} 0 R" for i in range(n))
    objects.append("<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>")
    font_id = 3 + 2 * n
    for i, (w, h) in enumerate(sizes):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] /Contents {4 + n + i - 0} 0 R "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>"
        )
    # page objects are 3..2+n; content streams follow at 3+n..2+2n
    objects = objects[:2] + [
        o.replace(f"/Contents {4 + n + i} 0 R", f"/Contents {3 + n + i} 0 R") for i, o in enumerate(objects[2:])
    ]
    for i in range(n):
        text = f"BT /F1 24 Tf 40 60 Td (Page {i + 1}) Tj ET"
        objects.append(f"<< /Length {len(text)} >>\nstream\n{text}\nendstream")
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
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


def _png_size(data):
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    return struct.unpack(">II", data[16:24])


# ---- parse_job / job_payload -------------------------------------------------


@pytest.mark.parametrize("fmt", ["svg", "png"])
@pytest.mark.parametrize("template", ["document-shell", "fulldoc", "sysml", "plots", "circuits"])
def test_svg_and_png_accepted_for_every_template_but_stocklabel(fmt, template):
    job = parse_job(valid_body(outputFormat=fmt, templateId=template))
    assert job.output_format == fmt
    assert job.makes_pdf is True
    assert job.content_type == "application/zip"
    assert job.dpi == (150 if fmt == "png" else None)


@pytest.mark.parametrize("fmt", ["svg", "png"])
def test_stocklabel_svg_and_png_refused(fmt):
    label = {"widthMm": 89.8, "heightMm": 29.0, "marginXMm": 2.0, "marginYMm": 2.0}
    with pytest.raises(JobRejected) as caught:
        parse_job(valid_body(outputFormat=fmt, templateId="stocklabel", labelSize=label))
    assert caught.value.reason == "outputFormat"


def test_html_and_docx_are_not_picture_paths():
    for fmt in ("html", "docx"):
        assert parse_job(valid_body(outputFormat=fmt)).makes_pdf is False
        assert parse_job(valid_body(outputFormat=fmt)).dpi is None
    assert parse_job(valid_body()).makes_pdf is True


@pytest.mark.parametrize("dpi", [72, 150, 300])
def test_png_dpi_in_range(dpi):
    assert parse_job(valid_body(outputFormat="png", dpi=dpi)).dpi == dpi


@pytest.mark.parametrize("dpi", [71, 301, 0, -1, 150.0, 150.5, "150", True, False, [150]])
def test_png_dpi_refused(dpi):
    with pytest.raises(JobRejected) as caught:
        parse_job(valid_body(outputFormat="png", dpi=dpi))
    assert caught.value.reason == "dpi"


@pytest.mark.parametrize("fmt", ["svg", "pdf", "html", "docx"])
def test_dpi_refused_without_png(fmt):
    with pytest.raises(JobRejected) as caught:
        parse_job(valid_body(outputFormat=fmt, dpi=150))
    assert caught.value.reason == "dpi"
    assert caught.value.message == "dpi is for outputFormat png"


@pytest.mark.parametrize(
    "overrides",
    [
        {"outputFormat": "svg"},
        {"outputFormat": "png"},
        {"outputFormat": "png", "dpi": 96},
        {"outputFormat": "png", "templateId": "fulldoc", "dpi": 300},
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


# ---- render plan ---------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["svg", "png"])
@pytest.mark.parametrize("template", ["document-shell", "fulldoc", "plots", "sysml"])
def test_plan_for_picture_is_the_pdf_plan(fmt, template):
    pdf = build_render_plan(parse_job(valid_body(outputFormat="pdf", templateId=template)))
    pic = build_render_plan(parse_job(valid_body(outputFormat=fmt, templateId=template)))
    assert pic == pdf


def test_plan_for_markdown_picture_is_the_pandoc_pdf_plan():
    base = valid_body(templateId="document-shell", body="# Title\n\nText")
    for fmt in ("svg", "png"):
        job = parse_job({**base, "outputFormat": fmt})
        pdf = parse_job({**base, "outputFormat": "pdf"})
        if job.input_kind != "markdown":
            pytest.skip("document-shell is not markdown here")
        assert build_render_plan(job) == build_render_plan(pdf)
        assert build_render_plan(job).output_path == "/tmp/out.pdf"


# ---- pdfinfo parsing and caps (injected runner) -----------------------------------


def _info(sizes, total=None):
    lines = [f"Pages:           {total or len(sizes)}"]
    for i, (w, h) in enumerate(sizes[:PICTURE_MAX_PAGES], 1):
        lines.append(f"Page {i:4d} size: {w} x {h} pts (A4)")
    return "\n".join(lines) + "\n"


def test_parse_pdfinfo():
    pages, sizes = parse_pdfinfo(_info([_A4, (612, 792)]))
    assert pages == 2
    assert sizes == {1: _A4, 2: (612.0, 792.0)}
    with pytest.raises(PictureError):
        parse_pdfinfo("nothing")


def test_page_pixels_round_up_like_pdftocairo():
    assert page_pixels(_A4, 150) == (1241, 1754)
    assert page_pixels(_A4, 72) == (596, 842)
    assert page_pixels((612.0, 792.0), 100) == (850, 1100)


class FakeTools:
    def __init__(self, info, png_bytes=None):
        self.info = info
        self.calls = []
        self.files = {}

    def run(self, argv):
        self.calls.append(argv)
        if argv[0] == "pdfinfo":
            return self.info
        out = argv[-1]
        if "-svg" in argv:
            self.files[out] = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>'
        else:
            self.files[out + ".png"] = b"\x89PNG\r\n\x1a\n" + b"\0" * 20
        return ""

    def read(self, path):
        return self.files.pop(path)


def test_convert_with_injected_runner_svg():
    tools = FakeTools(_info([_A4] * 3))
    data, message = convert_pages("/tmp/out.pdf", "svg", None, tools.run, tools.read)
    assert message is None
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert names == ["page-001.svg", "page-002.svg", "page-003.svg"]
    converts = [c for c in tools.calls if c[0] == "pdftocairo"]
    assert [c[c.index("-f") + 1] for c in converts] == ["1", "2", "3"]
    assert all(c[c.index("-l") + 1] == c[c.index("-f") + 1] for c in converts)


def test_convert_with_injected_runner_png_arguments():
    tools = FakeTools(_info([_A4]))
    data, message = convert_pages("/tmp/out.pdf", "png", 96, tools.run, tools.read)
    argv = [c for c in tools.calls if c[0] == "pdftocairo"][0]
    assert "-singlefile" in argv and "-transp" not in argv
    assert argv[argv.index("-r") + 1] == "96"
    assert zipfile.ZipFile(io.BytesIO(data)).namelist() == ["page-001.png"]


def test_more_than_eight_pages_is_the_exact_cap_message_and_converts_nothing():
    tools = FakeTools(_info([_A4] * 8, total=9))
    data, message = convert_pages("/tmp/out.pdf", "svg", None, tools.run, tools.read)
    assert data is None
    assert message == (
        "svg and png return at most 8 pages; this document has 9 pages. "
        "Fix: send outputFormat pdf, or render a shorter document."
    )
    assert [c[0] for c in tools.calls] == ["pdfinfo"]


def test_eight_pages_is_allowed():
    tools = FakeTools(_info([_A4] * 8))
    data, message = convert_pages("/tmp/out.pdf", "svg", None, tools.run, tools.read)
    assert message is None and len(zipfile.ZipFile(io.BytesIO(data)).namelist()) == 8


def test_pixel_cap_message_names_page_size_and_dpi():
    a3 = (841.89, 1190.55)
    big = (3000.0, 3000.0)
    tools = FakeTools(_info([_A4, big]))
    data, message = convert_pages("/tmp/out.pdf", "png", 300, tools.run, tools.read)
    w, h = page_pixels(big, 300)
    assert data is None
    assert message == (
        f"page 2 is {w} by {h} px at 300 dpi, over the 20 million pixel cap. Fix: send a lower dpi."
    )
    assert [c[0] for c in tools.calls] == ["pdfinfo"]
    # A3 at 300 dpi is under the cap, and svg has no pixel cap.
    assert check_caps(1, {1: a3}, "png", 300) is None
    assert check_caps(1, {1: big}, "svg", None) is None
    assert w * h > PICTURE_MAX_PIXELS


def test_empty_or_non_image_output_is_an_error():
    tools = FakeTools(_info([_A4]))
    tools.read = lambda path: b""
    with pytest.raises(PictureError):
        convert_pages("/tmp/out.pdf", "svg", None, tools.run, tools.read)


# ---- real poppler ----------------------------------------------------------------


def _real(fmt, sizes, dpi=None, tmp_path=None):
    pdf = tmp_path / "in.pdf"
    pdf.write_bytes(make_pdf(sizes))

    def run(argv):
        done = subprocess.run(argv, capture_output=True, check=True)
        return done.stdout.decode()

    def read(path):
        data = Path(path).read_bytes()
        Path(path).unlink()
        return data

    return convert_pages(str(pdf), fmt, dpi, run, read, workdir=str(tmp_path))


@needs_poppler
def test_real_svg_is_well_formed_and_clean(tmp_path):
    data, message = _real("svg", [_A4, _A4], tmp_path=tmp_path)
    assert message is None
    archive = zipfile.ZipFile(io.BytesIO(data))
    assert archive.namelist() == ["page-001.svg", "page-002.svg"]
    for name in archive.namelist():
        text = archive.read(name).decode()
        root = ElementTree.fromstring(text)
        assert root.tag.endswith("svg")
        assert "<script" not in text.lower()
        assert not re.search(r"""(?:xlink:)?href\s*=\s*["']https?://""", text, re.I)
        assert "font-family" not in text and "@font-face" not in text and "<font" not in text


@needs_poppler
@pytest.mark.parametrize("dpi", [72, 150])
def test_real_png_size_follows_dpi_and_corner_is_white(tmp_path, dpi):
    data, message = _real("png", [_A4], dpi=dpi, tmp_path=tmp_path)
    assert message is None
    png = zipfile.ZipFile(io.BytesIO(data)).read("page-001.png")
    width, height = _png_size(png)
    ew, eh = page_pixels(_A4, dpi)
    assert (width, height) == (ew, eh)
    assert _corner_is_white(png)


def _corner_is_white(png):
    import zlib

    pos, idat, ihdr = 8, b"", None
    while pos < len(png):
        (length,) = struct.unpack(">I", png[pos : pos + 4])
        kind = png[pos + 4 : pos + 8]
        body = png[pos + 8 : pos + 8 + length]
        if kind == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat += body
        pos += 12 + length
    width, height, depth, ctype = ihdr[0], ihdr[1], ihdr[2], ihdr[3]
    assert depth == 8 and ctype in (2, 6), "expected 8-bit RGB or RGBA"
    raw = zlib.decompress(idat)
    bpp = 3 if ctype == 2 else 4
    # The first pixel of the first scanline has no left or upper neighbour, so
    # every PNG filter stores it as is.
    row = raw[1 : 1 + bpp]
    return list(row[:3]) == [255, 255, 255] and (bpp == 3 or row[3] == 255)


@needs_poppler
def test_real_over_eight_pages_and_over_pixel_cap(tmp_path):
    data, message = _real("svg", [_A4] * 9, tmp_path=tmp_path)
    assert data is None and "this document has 9 pages" in message
    data, message = _real("png", [(2000.0, 2000.0)], dpi=300, tmp_path=tmp_path)
    assert data is None and message.startswith("page 1 is 8334 by 8334 px at 300 dpi")


# ---- sandbox path -----------------------------------------------------------------


def _run_sandbox(monkeypatch, tmp_path, payload, pdf_bytes, capsysbinary, fake_run=None):
    """Drive render_to_stdout with the compile step replaced by a canned PDF."""
    out_pdf = tmp_path / "out.pdf"

    def fake_run_cmd(command):
        if command[0] in ("pdfinfo", "pdftocairo"):
            return real_run(command)
        out_pdf.write_bytes(pdf_bytes)
        return b""

    def real_run(command):
        argv = [str(tmp_path / "in.pdf") if a == "/tmp/out.pdf" else a for a in command]
        done = subprocess.run(argv, capture_output=True, check=True)
        return done.stdout

    (tmp_path / "in.pdf").write_bytes(pdf_bytes)
    monkeypatch.setattr(sandbox_render, "_run", fake_run or fake_run_cmd)
    return out_pdf


def test_sandbox_returns_zip_with_page_001_first(monkeypatch, tmp_path, capsysbinary):
    pdf = make_pdf([_A4, _A4])
    seen = {}

    def run(command):
        if command[0] == "pdfinfo":
            return _info([_A4, _A4]).encode()
        if command[0] == "pdftocairo":
            seen.setdefault("calls", []).append(command)
            out = command[-1] if "-svg" in command else command[-1] + ".png"
            Path(out).write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"/>')
            return b""
        Path("/tmp/out.pdf").write_bytes(pdf)
        return b""

    monkeypatch.setattr(sandbox_render, "_run", run)
    monkeypatch.setattr(sandbox_render, "_pdf_layout_check", lambda *a, **k: None)
    monkeypatch.setattr(sandbox_render, "check_pdfcheck_binary", lambda: None)
    payload = job_payload(parse_job(valid_body(outputFormat="svg", templateId="document-shell", body="Hello")))
    import json

    code = sandbox_render.render_to_stdout(json.dumps(payload).encode())
    captured = capsysbinary.readouterr()
    assert code == 0
    names = zipfile.ZipFile(io.BytesIO(captured.out)).namelist()
    assert names == ["page-001.svg", "page-002.svg"]
    assert not list(Path("/tmp").glob("picture-*"))


@needs_poppler
def test_sandbox_real_poppler_over_eight_pages_is_cap(monkeypatch, tmp_path, capsysbinary):
    import json

    pdf = make_pdf([_A4] * 9)
    real = subprocess.run

    def run(command):
        if command[0] in ("pdfinfo", "pdftocairo"):
            return real(command, capture_output=True, check=True).stdout
        Path("/tmp/out.pdf").write_bytes(pdf)
        return b""

    monkeypatch.setattr(sandbox_render, "_run", run)
    monkeypatch.setattr(sandbox_render, "_pdf_layout_check", lambda *a, **k: None)
    payload = job_payload(parse_job(valid_body(outputFormat="png", body="Hello")))
    code = sandbox_render.render_to_stdout(json.dumps(payload).encode())
    captured = capsysbinary.readouterr()
    assert code == 11
    assert captured.out == b""
    err = captured.err.decode()
    assert "ENDLEAF_STATUS cap" in err
    assert "svg and png return at most 8 pages; this document has 9 pages." in err


# ---- HTTP: content type ------------------------------------------------------------


def test_picture_job_returns_application_zip(client, auth, runner):
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as archive:
        archive.writestr("page-001.svg", "<svg/>")
    runner.outcome = Outcome(kind="ok", body=zipped.getvalue(), content_type=parse_job(valid_body(outputFormat="svg")).content_type)
    response = client.post("/v1/jobs", json=valid_body(outputFormat="svg"), headers=auth)
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("application/zip")
    assert runner.calls[0].output_format == "svg"
    response = client.post("/v1/jobs", json=valid_body(outputFormat="png", dpi=96), headers=auth)
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("application/zip")
    assert runner.calls[1].dpi == 96


def test_http_refuses_dpi_with_svg(client, auth, runner):
    response = client.post("/v1/jobs", json=valid_body(outputFormat="svg", dpi=96), headers=auth)
    assert response.status_code == 400
    assert response.get_json()["field"] == "dpi"
    assert runner.calls == []


# ---- image and package set ------------------------------------------------------------


def _dockerfile():
    return (_ROOT / "container/Dockerfile.endleaf").read_text(encoding="utf-8")


def test_dockerfile_keeps_poppler_and_bakes_pictures():
    text = _dockerfile()
    assert "apt-get install -y --no-install-recommends poppler-utils" in text
    purge = [line for line in text.splitlines() if "apt-get purge" in line]
    assert purge and all("poppler" not in line for line in purge)
    assert "pdftocairo -svg" in text and "pdftocairo -png" in text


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
