# Copyright (C) 2026 Inkmirage (Endleaf render worker modifications)
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ENDLEAF-R83: apostrophe gap, document-shell title and float order.

APOS: U+0027, U+2018 and U+2019 are in xeCJK's Default class, so "agent's"
sets as one word. Gaps are measured from glyph positions in the PDF; text
extraction hides the gap. zh-TW fullwidth commas and full stops keep their
fullwidth advance.

TITLE: a leading "# Title" in Markdown with no title becomes the title.
FLOAT: flafter keeps a fence below the title and the text before it.

The render tests run the worker's own Pandoc command (build_render_plan) on
this checkout's files with a local Pandoc 3 and XeLaTeX, and skip without
them. ENDLEAF_TEST_PANDOC may name the Pandoc binary when it is not on PATH.
ENDLEAF_TEST_ARTIFACTS, when set, receives the PDFs and page PNGs.
"""

import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from colophon.enums import JobSpec
from colophon.limits import SHARE_ROOT
from colophon.render_plan import build_render_plan
from colophon.templates import compose_with_body_line

_ROOT = Path(__file__).resolve().parents[2]
_SHARE = _ROOT / "colophon/share"
_OWNED = _SHARE / "templates/owned"
_DIAGRAM = _ROOT / "vendor/diagram/diagram.lua"
_NONESCAPE = Path("/usr/local/bin/xelatex-nonescape")
_LANES = ("Weft", "InstruMeasure", "Investor")


def _pandoc():
    found = os.environ.get("ENDLEAF_TEST_PANDOC") or shutil.which("pandoc")
    if not found or not Path(found).exists():
        return None
    out = subprocess.run([found, "--version"], capture_output=True, text=True).stdout
    match = re.match(r"pandoc (\d+)", out)
    return found if match and int(match.group(1)) >= 3 else None


_PANDOC = _pandoc()
_XELATEX = shutil.which("xelatex")
_shell = pytest.mark.skipif(
    _PANDOC is None or _XELATEX is None or not _DIAGRAM.exists(), reason="pandoc 3 / xelatex not installed"
)
_tex = pytest.mark.skipif(_XELATEX is None, reason="xelatex is not installed")


def _keep(path, name):
    """Copy a PDF to ENDLEAF_TEST_ARTIFACTS with a 110 dpi PNG of each page and a 200 dpi
    crop of the top of page 1."""
    out = os.environ.get("ENDLEAF_TEST_ARTIFACTS")
    if not out:
        return
    dest = Path(out)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(path, dest / f"{name}.pdf")
    if shutil.which("pdftoppm"):
        subprocess.run(["pdftoppm", "-r", "110", "-png", str(path), str(dest / name)], check=False, timeout=60)
        top = ["-r", "200", "-png", "-singlefile", "-f", "1", "-l", "1", "-x", "0", "-y", "0", "-W", "1654", "-H", "1000"]
        subprocess.run(["pdftoppm", *top, str(path), str(dest / f"{name}-top")], check=False, timeout=60)


def _markdown(tmp_path, source, output_format="pdf", lane="InstruMeasure"):
    """The worker's Markdown command, with the image paths mapped to this checkout."""
    job = JobSpec(source=source, input_kind="markdown", output_format=output_format, lane=lane)
    plan = build_render_plan(job)
    (command,) = plan.commands
    (source_path,) = plan.files
    (tmp_path / "input.md").write_text(source, encoding="utf-8")
    lock = _SHARE / "lock-diagram.lua"
    if not _NONESCAPE.exists():
        lock = tmp_path / "lock.lua"
        lock.write_text((_SHARE / "lock-diagram.lua").read_text(encoding="utf-8").replace(str(_NONESCAPE), "xelatex"))
    out = tmp_path / Path(plan.output_path).name
    local = {
        "pandoc": _PANDOC,
        source_path: str(tmp_path / "input.md"),
        plan.output_path: str(out),
        f"{SHARE_ROOT}/diagram.lua": str(_DIAGRAM),
        f"{SHARE_ROOT}/lock-diagram.lua": str(lock),
    }
    if output_format == "docx":
        # The image bakes reference.docx from Pandoc's default data file; do the same here.
        ref = tmp_path / "reference.docx"
        subprocess.run([_PANDOC, "-o", str(ref), "--print-default-data-file", "reference.docx"], check=True)
        local[f"{SHARE_ROOT}/templates/{lane}/reference.docx"] = str(ref)
    argv = []
    for arg in command:
        if arg in local:
            arg = local[arg]
        elif arg.startswith(SHARE_ROOT + "/"):
            arg = str(_SHARE) + arg[len(SHARE_ROOT) :]
        elif "-cnf-line=open" in arg and not _NONESCAPE.exists():
            continue
        argv.append(arg)
    env = dict(os.environ, TEXINPUTS=f".:{_SHARE / 'tex'}//:")
    done = subprocess.run(argv, cwd=tmp_path, capture_output=True, env=env, timeout=300)
    assert done.returncode == 0, (done.stdout + done.stderr)[-3000:]
    return out


def _lines(pdf, page_no=0):
    """Text lines of one page: (text, [chars], bbox). Chars are pdfminer LTChar."""
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LAParams, LTChar, LTTextContainer, LTTextLine

    page = list(extract_pages(str(pdf), laparams=LAParams()))[page_no]
    rows = []

    def walk(item):
        if isinstance(item, LTTextLine):
            chars = [c for c in item if isinstance(c, LTChar)]
            rows.append(("".join(c.get_text() for c in chars), chars, item.bbox))
        elif isinstance(item, LTTextContainer) or hasattr(item, "__iter__"):
            for child in item:
                walk(child)

    walk(page)
    return page, rows


def _figures(page):
    from pdfminer.layout import LTFigure, LTImage

    return [item for item in page if isinstance(item, (LTFigure, LTImage))]


def _gaps(rows, phrase):
    """Distance (pt) from the letter before the apostrophe in ``phrase`` to the letter after it,
    the word space at the yardstick, the font size and the apostrophe's font.

    The last real space in ``phrase`` is the yardstick, e.g. the one before "point" in
    "agent’s point". Line text
    holds glyphs only (pdfminer keeps spaces out of LTChar), so the phrase is matched without spaces.
    """
    yard = len(phrase[: phrase.rindex(" ")].replace(" ", ""))
    bare = phrase.replace(" ", "")
    for text, chars, _ in rows:
        at = text.find(bare)
        if at < 0:
            continue
        start = at + yard
        apos = at + max(bare.find("’"), bare.find("'"))
        t, mark, s = chars[apos - 1], chars[apos], chars[apos + 1]
        space = chars[start].x0 - chars[start - 1].x1
        # From the end of "t" to the start of "s": the apostrophe's whole advance plus any glue.
        # A fullwidth CJK quote is one em wide with its ink at one side, so the gap hides inside
        # its box; the advance shows it.
        return s.x0 - t.x1, space, mark.size, mark.fontname
    raise AssertionError(f"{phrase!r} not found in {[r[0] for r in rows]}")


def _numbered(texts, name):
    """True when ``name`` is set as section 1 (number and name on one line or two)."""
    bare = name.replace(" ", "")
    for i, text in enumerate(texts):
        if text == "1" + bare or (text == "1" and i + 1 < len(texts) and texts[i + 1] == bare):
            return True
    return False


def _advance_after(rows, left, right):
    """x distance from the end of ``left`` to the start of ``right`` (both one CJK char) and the em."""
    for text, chars, _ in rows:
        at = text.find(left)
        if at < 0 or at + 2 >= len(text) or text[at + 2] != right:
            continue
        em = chars[at].x1 - chars[at].x0
        return chars[at + 2].x0 - chars[at].x1, em
    raise AssertionError(f"{left}?{right} not found")


_PUMP = r"""\begin{tikzpicture}[>=stealth, font=\small]
  \node[draw, rounded corners, minimum width=18mm, minimum height=8mm] (v1) at (0,0) {V-101};
  \node[draw, circle, minimum size=10mm] (p1) at (3.2,0) {P-101};
  \node[draw, rounded corners, minimum width=18mm, minimum height=8mm] (v2) at (6.4,0) {V-102};
  \draw[->] (v1) -- (p1);
  \draw[->] (p1) -- (v2);
\end{tikzpicture}"""

_USABILITY = (
    "# Bench pump note\n\n"
    "A short Markdown note with one TikZ figure, used to check Endleaf from an agent's point of view.\n\n"
    "Typed quote: an agent’s view. Straight: an agent\\'s view. Quoted: ‘word’ here.\n\n"
    "蝶頁會保存文件，讓代理編輯修訂版。接著再編排「修訂版」，然後完成。\n\n"
    '```{.tikz caption="Pump loop" alt="Valve V-101, pump P-101 and valve V-102 in a horizontal line"}\n'
    f"{_PUMP}\n```\n\n"
    "# Notes\n\nA later level-1 heading stays a numbered section.\n"
)


def _assert_apostrophes(rows):
    for word in ("agent’s point", "quote: an agent’s", "Straight: an agent's"):
        try:
            advance, space, size, font = _gaps(rows, word)
        except AssertionError:
            if word == "Straight: an agent's":
                # Pandoc may still curl the escaped quote; the U+2019 cases carry the check.
                continue
            raise
        assert space > 1.5, (word, space)
        # Pagella's quote is 0.278 em; the CJK one was a full em (about four word spaces).
        assert advance < 0.4 * size and advance < 1.5 * space, (word, advance, space, size)
        assert "CJK" not in font, (word, font)


def _assert_fullwidth(rows):
    # 」 then ， is kerned together by xeCJK on purpose, so only a mark between two ideographs is probed.
    for left, right in (("件，讓", None), ("版。接", None), ("排「修", None)):
        gap, em = _advance_after(rows, left[0], left[2])
        # Fullwidth: the mark takes most of an em. Collapsed (halfwidth) would be about half.
        assert gap > 0.8 * em, (left, gap, em)


@_shell
@pytest.mark.parametrize("lane", _LANES)
def test_document_shell_apostrophe_is_one_word_and_zh_punct_stays_fullwidth(tmp_path, lane):
    pdf = _markdown(tmp_path, _USABILITY, lane=lane)
    _keep(pdf, f"r83-shell-{lane}")
    _, rows = _lines(pdf)
    _assert_apostrophes(rows)
    _assert_fullwidth(rows)


@_shell
def test_leading_heading_is_the_title_and_the_fence_stays_below(tmp_path):
    pdf = _markdown(tmp_path, _USABILITY)
    _keep(pdf, "r83-shell-title-float")
    page, rows = _lines(pdf)
    texts = [r[0] for r in rows]
    title = next(r for r in rows if r[0] == "Benchpumpnote")
    assert not _numbered(texts, "Bench pump note"), texts
    assert _numbered(texts, "Notes"), texts
    # The title is set larger than the body and is the top text on the page.
    assert title[1][0].size > 14
    assert title[2][3] == max(r[2][3] for r in rows)
    figures = _figures(page)
    assert figures, "the fence is not on page 1"
    figure_top = max(f.bbox[3] for f in figures)
    opening = next(r for r in rows if "pointofview" in r[0])
    assert figure_top < title[2][1], (figure_top, title[2])
    assert figure_top < opening[2][1], (figure_top, opening[2])


# The source of the 2026-11-30 usability note, as sent.
_NOTE = (
    "# Bench pump note\n\n"
    "A short Markdown note with one TikZ figure, used to check Endleaf from an agent's point of view.\n\n"
    "The loop has a valve, a pump and a second valve in series.\n\n"
    '```{.tikz caption="Pump loop" alt="Valve V-101, pump P-101 and valve V-102 in a horizontal line"}\n'
    f"{_PUMP}\n```\n"
)


@_shell
def test_usability_note_renders_title_prose_then_figure(tmp_path):
    pdf = _markdown(tmp_path, _NOTE)
    _keep(pdf, "r83-usability-note")
    page, rows = _lines(pdf)
    texts = [r[0] for r in rows]
    assert texts[0] == "Benchpumpnote" and not _numbered(texts, "Bench pump note"), texts
    advance, space, size, font = _gaps(rows, "agent’s point")
    assert advance < 0.4 * size and "CJK" not in font, (advance, font)
    figure_top = max(f.bbox[3] for f in _figures(page))
    prose_bottom = min(r[2][1] for r in rows if "series" in r[0])
    assert figure_top < prose_bottom


@_shell
def test_yaml_title_keeps_the_leading_heading_as_a_section(tmp_path):
    source = "---\ntitle: Kept title\n---\n\n# Intro\n\nBody text.\n"
    pdf = _markdown(tmp_path, source)
    _, rows = _lines(pdf)
    texts = [r[0] for r in rows]
    assert "Kepttitle" in texts
    assert _numbered(texts, "Intro"), texts


@_shell
def test_heading_that_is_not_first_is_not_taken(tmp_path):
    pdf = _markdown(tmp_path, "Opening text.\n\n# Later\n\nMore.\n")
    _, rows = _lines(pdf)
    texts = [r[0] for r in rows]
    assert _numbered(texts, "Later"), texts


@_shell
def test_html_and_docx_carry_the_same_title(tmp_path):
    source = "# Bench pump note\n\nAn agent's note.\n\n# Notes\n\nMore.\n"
    (tmp_path / "h").mkdir()
    html = _markdown(tmp_path / "h", source, "html")
    text = html.read_text(encoding="utf-8")
    assert re.search(r"<title>\s*Bench pump note\s*</title>", text)
    assert not re.search(r"<h1[^>]*id=\"bench-pump-note\"", text)
    assert re.search(r"<h1[^>]*>\s*Notes\s*</h1>", text)
    (tmp_path / "d").mkdir()
    docx = _markdown(tmp_path / "d", source, "docx")
    xml = zipfile.ZipFile(docx).read("word/document.xml").decode("utf-8")
    title_para = re.search(r'<w:pStyle w:val="Title"\s*/>.*?</w:p>', xml, re.S)
    assert title_para and "Bench pump note" in title_para.group(0)
    assert xml.count("Bench pump note") == 1


@_tex
def test_fulldoc_apostrophe_is_one_word(tmp_path):
    body = (
        "\\section{Bench}\n"
        "Seen from an agent's point of view, and typed: an agent’s view.\n\n"
        "蝶頁會保存文件，讓代理編輯修訂版。接著再編排「修訂版」，然後完成。\n"
    )
    tex, _ = compose_with_body_line("fulldoc", "InstruMeasure", body, root=_OWNED)
    (tmp_path / "job.tex").write_text(tex, encoding="utf-8")
    env = dict(os.environ, TEXINPUTS=f".:{_SHARE / 'tex'}//:")
    subprocess.run(
        ["xelatex", "-interaction=nonstopmode", "-halt-on-error", "job.tex"],
        cwd=tmp_path, env=env, capture_output=True, timeout=240,
    )
    pdf = tmp_path / "job.pdf"
    assert pdf.exists(), (tmp_path / "job.log").read_text(errors="replace")[-2000:]
    _keep(pdf, "r83-fulldoc")
    _, rows = _lines(pdf)
    # TeX ligatures turn the typed ' into U+2019 in fulldoc.
    for word in ("agent’s point", "typed: an agent’s"):
        advance, space, size, font = _gaps(rows, word)
        assert advance < 0.4 * size and advance < 1.5 * space, (word, advance, space, size)
        assert "CJK" not in font, (word, font)
    _assert_fullwidth(rows)


def test_type_stack_declares_the_quotes_default_and_keeps_cjk_punct():
    stack = (_SHARE / "tex/latex/colophon-v1/endleaf-type.tex").read_text(encoding="utf-8")
    assert '\\xeCJKDeclareCharClass{Default}{"0027, "2018, "2019}' in stack
    assert "\\xeCJKsetup{CJKpunct" not in stack
    assert "punctstyle" not in stack


@pytest.mark.parametrize("lane", _LANES)
def test_lane_templates_load_flafter_and_an_empty_byline(lane):
    text = (_SHARE / f"templates/{lane}/pandoc.latex").read_text(encoding="utf-8")
    assert "\\usepackage{flafter}" in text
    assert text.index("\\input{endleaf-type.tex}") > text.index("\\usepackage{xeCJK}")
    assert "\\date{$date$}" in text
    assert "[H]" not in text


def test_title_filter_runs_first_and_only_for_markdown():
    md = build_render_plan(JobSpec(source="# T\n", input_kind="markdown", output_format="pdf", lane="Weft"))
    (command,) = md.commands
    filters = [command[i + 1] for i, arg in enumerate(command) if arg == "--lua-filter"]
    assert filters == [
        f"{SHARE_ROOT}/title-heading.lua",
        f"{SHARE_ROOT}/lock-diagram.lua",
        f"{SHARE_ROOT}/diagram.lua",
    ]
    for fmt in ("html", "docx"):
        (other,) = build_render_plan(
            JobSpec(source="# T\n", input_kind="markdown", output_format=fmt, lane="Weft")
        ).commands
        assert f"{SHARE_ROOT}/title-heading.lua" in other
    (tex,) = build_render_plan(
        JobSpec(source="\\section{T}\n", input_kind="tex", output_format="html", lane="Weft")
    ).commands
    assert f"{SHARE_ROOT}/title-heading.lua" not in tex


def test_title_filter_takes_only_a_leading_level_one_heading():
    lua = (_SHARE / "title-heading.lua").read_text(encoding="utf-8")
    assert "doc.meta.title ~= nil" in lua
    assert "doc.blocks[1]" in lua
    assert "first.level ~= 1" in lua
