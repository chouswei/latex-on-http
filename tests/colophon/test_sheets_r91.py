# Copyright (C) 2026 Inkmirage (Endleaf render worker modifications)
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ENDLEAF-R91. Built-in P&ID styles and drawing-sheet page macros."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from colophon.templates import ALLOWED_INPUTS, TEMPLATE_IDS, compose

_ROOT = Path(__file__).resolve().parents[2]
_OWNED = _ROOT / "colophon/share/templates/owned"
_SHARE = _ROOT / "colophon/share/tex/latex/colophon-v1"
_PID = _SHARE / "endleaf-pid.tex"
_SHEET = _SHARE / "endleaf-sheet.tex"
_PAGES_ENV = "ENDLEAF_TEST_PAGES_DIR"
_TEXINPUTS = os.pathsep.join(
    (
        str(_SHARE),
        str(_ROOT / "colophon/share/tex/latex/endleaf-floorplan"),
        str(_ROOT / "colophon/share/tex/latex/sysml-tikz"),
        str(_ROOT / "vendor/pidcircuittikz"),
        "",
    )
)
_HAVE_TOOLS = all(shutil.which(t) for t in ("xelatex", "pdfinfo", "pdftotext"))
_NEEDS_TEX = pytest.mark.skipif(not _HAVE_TOOLS, reason="xelatex or poppler is not installed")


def _strip(text):
    return "\n".join(line.split("%", 1)[0] for line in text.splitlines())


def _read(path):
    return path.read_text(encoding="utf-8")


def test_both_files_exist_and_are_allowed_inputs():
    for path in (_PID, _SHEET):
        assert path.is_file()
        assert path.name in ALLOWED_INPUTS
        assert "Copyright (C) 2026 Inkmirage" in _read(path)
        assert "ENDLEAF-R91" in _read(path)


def test_inputs_are_wired_into_the_right_preambles_only():
    pid = "\\input{endleaf-pid.tex}"
    sheet = "\\input{endleaf-sheet.tex}"
    shared = _strip(_read(_SHARE / "colophon-v1-preamble.tex"))
    kinds = _strip(_read(_SHARE / "endleaf-kinds.tex"))
    assert pid in shared and pid in kinds
    assert shared.index("circuits.pid.ISO14617") < shared.index(pid)
    assert kinds.index("circuits.pid.ISO14617") < kinds.index(pid)
    assert sheet not in shared and sheet not in kinds
    for template_id in TEMPLATE_IDS:
        text = _strip(_read(_OWNED / template_id / "preamble.tex"))
        if template_id == "fulldoc":
            assert sheet in text
            assert text.index("\\input{endleaf-fit.tex}") < text.index(sheet)
            assert text.index("\\input{endleaf-layout.tex}") < text.index(sheet)
        else:
            assert sheet not in text
    for lane_file in (_SHARE / "templates").rglob("*"):
        if lane_file.is_file():
            assert "endleaf-sheet.tex" not in _read(lane_file)


@pytest.mark.parametrize("path", [_PID, _SHEET], ids=["pid", "sheet"])
def test_kernel_files_load_no_package_and_keep_the_type_floor(path):
    code = _strip(_read(path))
    assert "\\usepackage" not in code
    assert "\\RequirePackage" not in code
    assert "\\usetikzlibrary" not in code
    assert "\\resizebox" not in code
    for small in ("\\tiny", "\\scriptsize"):
        assert small not in code
    assert not re.search(r"\\fontsize\{\s*[0-6](\.\d+)?\s*\}", code)
    assert "\\pagestyle" not in code
    assert "\\setcounter{page}" not in code


def _xelatex(tmp_path, tex, runs=2):
    (tmp_path / "job.tex").write_text(tex, encoding="utf-8")
    env = os.environ.copy()
    env["TEXINPUTS"] = _TEXINPUTS + env.get("TEXINPUTS", "")
    for _ in range(runs):
        done = subprocess.run(
            ["xelatex", "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error", "job.tex"],
            cwd=tmp_path, check=False, timeout=240, capture_output=True, env=env,
        )
        log = (tmp_path / "job.log").read_text(encoding="utf-8", errors="replace")
        assert done.returncode == 0, log[-2500:]
    return tmp_path / "job.pdf", log


def _sizes(pdf):
    out = subprocess.run(
        ["pdfinfo", "-f", "1", "-l", "99", str(pdf)], check=True, capture_output=True, text=True
    ).stdout
    return [
        (float(m.group(1)), float(m.group(2)))
        for m in re.finditer(r"^Page\s+\d+\s+size:\s+([0-9.]+)\s+x\s+([0-9.]+)", out, re.M)
    ]


def _page_text(pdf, page):
    return subprocess.run(
        ["pdftotext", "-layout", "-f", str(page), "-l", str(page), str(pdf), "-"],
        check=True, capture_output=True, text=True,
    ).stdout


_PID_BODY = r"""
\begin{tikzpicture}
  \draw[pid process] (0,0) -- (3,0);
  \draw[pid signal] (0,1) -- (3,1);
  \draw[pid mechanical] (0,2) -- (3,2);
  \draw[pid flow] (0,0) -- (3,0);
  \draw[pid flow=0.25] (0,1) -- (3,1);
  \node[pid open] at (4,1) {open};
  \node[pid junction] at (1.5,0) {};
  \node[pid off sheet=to sheet 2] at (4,0) {};
  \node[pid instrument] at (6,1) {LI\\101};
\end{tikzpicture}
"""


@_NEEDS_TEX
def test_every_pid_style_compiles_under_the_pidcircuit_preamble(tmp_path):
    tex = compose("pidcircuit", "lane-a", _PID_BODY, _OWNED)
    _xelatex(tmp_path, tex, runs=1)


def _wide_picture(label):
    return (
        "\\begin{tikzpicture}[x=1mm,y=1mm]\n"
        "  \\draw[pid process] (0,0) -- (230,0);\n"
        "  \\draw[pid process] (60,0) -- (60,60);\n"
        "  \\draw[pid signal] (120,60) -- (120,0);\n"
        "  \\draw[pid mechanical] (180,0) -- (180,40);\n"
        "  \\draw[pid flow] (0,0) -- (230,0);\n"
        "  \\node[pid junction] at (60,0) {};\n"
        f"  \\node[draw, minimum width=30mm, minimum height=14mm, font=\\small] at (120,70) {{{label}}};\n"
        "  \\node[pid open] at (180,50) {open};\n"
        "  \\node[pid off sheet=to sheet 2] at (200,0) {};\n"
        "\\end{tikzpicture}\n"
    )


_SHEET_BODY = (
    "\\EndleafSheetMeta{Pump skid review}{rev-3}{2026-12-04}{A. Engineer}\n"
    "First paragraph before the set.\n\n"
    "\\begin{EndleafSheet}{1}{2}{Feed section}\n" + _wide_picture("Pump P-101") + "\\end{EndleafSheet}\n"
    "\\begin{EndleafSheet}{2}{2}{Product section}\n" + _wide_picture("Tank T-201") + "\\end{EndleafSheet}\n"
    "\\begin{EndleafSheetNotes}{2}{2}{Product section}\n"
    "\\item Vent to safe location.\n\\item Slope the line back to the tank.\n"
    "\\end{EndleafSheetNotes}\n"
    "\\begin{EndleafTagIndex}\n"
    "P-101 & pump & 1 & Feed pump \\\\\nT-201 & tank & 2 & Product tank \\\\\n"
    "V-103 & valve & 1 & --- \\\\\n"
    "\\end{EndleafTagIndex}\n"
    "A normal paragraph after the set.\n"
)


@_NEEDS_TEX
def test_sheet_set_compiles_landscape_then_portrait(tmp_path):
    tex = compose("fulldoc", "lane-a", _SHEET_BODY, _OWNED)
    pdf, log = _xelatex(tmp_path, tex)
    sizes = _sizes(pdf)
    # portrait text page, sheet 1, sheet 2, notes, index, portrait closing page
    assert len(sizes) == 6, sizes
    assert sizes[0][0] < sizes[0][1]
    for width, height in sizes[1:5]:
        assert width > height
    assert sizes[5][0] < sizes[5][1]
    assert "Overfull \\hbox" not in log and "Overfull \\vbox" not in log
    pages = [_page_text(pdf, n) for n in range(1, 7)]
    assert "Sheet 1 of 2" in pages[1]
    assert "Sheet 2 of 2" in pages[2] and "notes" not in pages[2].split("Sheet 2 of 2")[1][:8]
    assert "Sheet 2 of 2, notes" in pages[3]
    assert "Sheet 2 notes: Product section" in pages[3]
    assert "Vent to safe location." in pages[3]
    assert "Tag index" in pages[4]
    assert "Pump skid review" in pages[1] and "rev-3, 2026-12-04" in pages[1]
    assert "Prepared by A. Engineer" in pages[1]
    for legend in ("Process line", "Signal line", "Mechanical link", "Open value marker",
                   "Junction", "Flow marker", "Off-sheet connector"):
        assert legend in pages[4]
    assert "A normal paragraph after the set." in pages[5]
    assert "Process line" not in pages[5]
    for number, text in enumerate(pages, start=1):
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        assert lines[-1] == str(number), (number, lines[-3:])
    blocks = re.findall(r"ENDLEAF_PAGEBLOCK (\d+) ", log)
    assert blocks == [str(n) for n in range(1, 7)]
    # every glyph at or above 7 pt: the checker's own word boxes are not needed,
    # pdffonts-free check is the source scan plus the fit log
    assert "ENDLEAF_WIDE_PICTURE" not in log
    # Page images are written only when a directory is named in the env var.
    pages_dir = os.environ.get(_PAGES_ENV)
    if pages_dir and shutil.which("pdftoppm"):
        out = Path(pages_dir)
        out.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["pdftoppm", "-r", "110", "-png", str(pdf), str(out / "page")],
            check=True,
        )


@_NEEDS_TEX
def test_second_index_page_has_no_legend(tmp_path):
    body = (
        "\\EndleafSheetMeta{Set}{rev-1}{2026-12-04}{}\n"
        "\\begin{EndleafTagIndex}\nA-1 & pump & 1 & --- \\\\\n\\end{EndleafTagIndex}\n"
        "\\begin{EndleafTagIndex}\nA-2 & pump & 1 & --- \\\\\n\\end{EndleafTagIndex}\n"
    )
    pdf, _log = _xelatex(tmp_path, compose("fulldoc", "lane-a", body, _OWNED))
    assert _page_text(pdf, 1).count("Process line") == 1
    assert "Process line" not in _page_text(pdf, 2)
    assert "Prepared by" not in _page_text(pdf, 1)


@_NEEDS_TEX
def test_thirty_index_rows_and_a_legend_fit_one_page(tmp_path):
    rows = "".join(f"P-{n:03d} & pump & 1 & Feed pump number {n} \\\\\n" for n in range(1, 31))
    body = (
        "\\EndleafSheetMeta{Set}{rev-1}{2026-12-04}{}\n"
        f"\\begin{{EndleafTagIndex}}\n{rows}\\end{{EndleafTagIndex}}\n"
    )
    pdf, log = _xelatex(tmp_path, compose("fulldoc", "lane-a", body, _OWNED))
    assert len(_sizes(pdf)) == 1
    assert "Overfull \\vbox" not in log and "Overfull \\hbox" not in log
    text = _page_text(pdf, 1)
    assert "P-030" in text and "Process line" in text


@_NEEDS_TEX
def test_tall_picture_at_the_floor_logs_wide_picture_height(tmp_path):
    body = (
        "\\EndleafSheetMeta{Set}{rev-1}{2026-12-04}{}\n"
        "\\begin{EndleafSheet}{1}{1}{Tall section}\n"
        "\\begin{tikzpicture}[x=1mm,y=1mm]\n"
        "  \\draw (0,0) rectangle (20,400);\n"
        "  \\node[font=\\fontsize{7}{8.4}\\selectfont] at (10,200) {Tank T-201};\n"
        "\\end{tikzpicture}\n"
        "\\end{EndleafSheet}\n"
    )
    _pdf, log = _xelatex(tmp_path, compose("fulldoc", "lane-a", body, _OWNED))
    assert "ENDLEAF_WIDE_PICTURE height=" in log
