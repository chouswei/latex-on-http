# Copyright (C) 2026 Inkmirage (Endleaf render worker modifications)
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Owner lock: one type stack on every human-facing PDF."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from colophon.templates import ALLOWED_INPUTS, TEMPLATE_IDS, compose
from tests.colophon.lanes import PROD_LANES

_ROOT = Path(__file__).resolve().parents[2]
_OWNED = _ROOT / "colophon/share/templates/owned"
_SHARE = _ROOT / "colophon/share"
_TYPE = _ROOT / "colophon/share/tex/latex/colophon-v1/endleaf-type.tex"
_TEXINPUTS = os.pathsep.join(
    (
        str(_ROOT / "colophon/share/tex/latex/colophon-v1"),
        str(_ROOT / "colophon/share/tex/latex/endleaf-floorplan"),
        str(_ROOT / "colophon/share/tex/latex/sysml-tikz"),
        str(_ROOT / "vendor/pidcircuittikz"),
        "",
    )
)


def _type_ready():
    if shutil.which("xelatex") is None or shutil.which("pdffonts") is None:
        return False
    if shutil.which("kpsewhich") is None:
        return False
    found = subprocess.run(
        ["kpsewhich", "texgyrepagella-regular.otf"],
        check=False,
        capture_output=True,
        text=True,
    )
    return found.returncode == 0 and bool(found.stdout.strip())


def test_templates_input_endleaf_type_after_cjk():
    assert "endleaf-type.tex" in ALLOWED_INPUTS
    text = _TYPE.read_text(encoding="utf-8")
    assert "texgyrepagella" in text
    assert "texgyreheros" in text
    assert "texgyrecursor" in text
    assert "\\usepackage{tgpagella}" not in text
    assert "\\setCJKmainfont" not in text
    assert "\\usepackage{xeCJK}" not in text
    for template_id in TEMPLATE_IDS:
        preamble = (_OWNED / template_id / "preamble.tex").read_text(encoding="utf-8")
        if template_id == "stocklabel":
            # ENDLEAF-R66-FIELDS. Heros without the TeX ligature mapping.
            assert "\\input{endleaf-label.tex}" in preamble
            continue
        assert "\\input{endleaf-type.tex}" in preamble
        assert preamble.index("\\setCJKmainfont{Noto Sans CJK TC}") < preamble.index(
            "\\input{endleaf-type.tex}"
        )
    for lane in PROD_LANES:
        for name in ("wrapper.tex", "pandoc.latex"):
            blob = (_SHARE / "templates" / lane / name).read_text(encoding="utf-8")
            assert "\\input{endleaf-type.tex}" in blob
            assert blob.index("\\setCJKmainfont{Noto Sans CJK TC}") < blob.index(
                "\\input{endleaf-type.tex}"
            )
            assert blob.index("\\input{endleaf-type.tex}") < blob.index(
                "\\input{colophon-v1-preamble.tex}"
            )
    lua = (_SHARE / "lock-diagram.lua").read_text(encoding="utf-8")
    assert lua.index("\\setCJKmainfont{Noto Sans CJK TC}") < lua.index(
        "\\input{endleaf-type.tex}"
    )
    assert lua.index("\\input{endleaf-type.tex}") < lua.index(
        "\\input{colophon-v1-preamble.tex}"
    )


@pytest.mark.skipif(not _type_ready(), reason="xelatex or TeX Gyre Pagella is not installed")
def test_composed_body_uses_pagella_heros_cursor_not_cmr(tmp_path):
    """pdffonts on a live PDF must show Pagella/Heros/Cursor, not CMR for body."""
    body = (
        "Body prose.\n\n"
        "{\\sffamily Diagram UI}\n\n"
        "{\\ttfamily PdMon.pump}\n"
    )
    tex = compose("document-shell", "lane-a", body, _OWNED)
    assert "\\input{endleaf-type.tex}" in tex
    work = tmp_path / "type-stack"
    work.mkdir()
    (work / "job.tex").write_text(tex, encoding="utf-8")
    env = os.environ.copy()
    env["TEXINPUTS"] = _TEXINPUTS + env.get("TEXINPUTS", "")
    completed = subprocess.run(
        [
            "xelatex",
            "-no-shell-escape",
            "-interaction=nonstopmode",
            "-halt-on-error",
            "job.tex",
        ],
        cwd=work,
        check=False,
        timeout=90,
        capture_output=True,
        env=env,
    )
    log = (work / "job.log").read_text(encoding="utf-8", errors="replace")
    assert completed.returncode == 0, log[-2000:]
    pdf = work / "job.pdf"
    assert pdf.is_file()
    fonts = subprocess.run(
        ["pdffonts", str(pdf)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert fonts.returncode == 0, fonts.stderr
    blob = fonts.stdout.lower().replace("-", "").replace(" ", "")
    assert "pagella" in blob
    assert "heros" in blob
    assert "cursor" in blob
    # Font names only, without the random six-letter subset tag (it may spell CMR).
    names = "\n".join(
        re.sub(r"^[A-Z]{6}\+", "", row.split()[0])
        for row in fonts.stdout.splitlines()[2:]
        if row.split()
    )
    names = names.lower().replace("-", "")
    for banned in ("cmr", "lmroman", "latinmodernroman"):
        assert banned not in names, fonts.stdout


def _compile_fonts(tmp_path, template_id, body, name):
    """Compose a template with a body, run xelatex, return pdffonts rows."""
    tex = compose(template_id, "lane-a", body, _OWNED)
    work = tmp_path / name
    work.mkdir()
    (work / "job.tex").write_text(tex, encoding="utf-8")
    env = os.environ.copy()
    env["TEXINPUTS"] = _TEXINPUTS + env.get("TEXINPUTS", "")
    completed = subprocess.run(
        ["xelatex", "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error", "job.tex"],
        cwd=work,
        check=False,
        timeout=120,
        capture_output=True,
        env=env,
    )
    log = (work / "job.log").read_text(encoding="utf-8", errors="replace")
    assert completed.returncode == 0, log[-2000:]
    fonts = subprocess.run(
        ["pdffonts", str(work / "job.pdf")], check=False, capture_output=True, text=True
    )
    assert fonts.returncode == 0, fonts.stderr
    names = [
        re.sub(r"^[A-Z]{6}\+", "", row.split()[0]).lower().replace("-", "")
        for row in fonts.stdout.splitlines()[2:]
        if row.split()
    ]
    return names, fonts.stdout


def _assert_no_computer_modern(names, raw):
    # Names only: the random six-letter subset tag may spell anything.
    for name in names:
        assert not re.match(r"(cm(r|mi|ex|sy|bx|tt|ss|sl)\d|lmroman|lmmath|latinmodern)", name), raw


_MATH_BODY = (
    "Body prose with inline $E=mc^2$ and $\\alpha+\\beta=\\sum_{i=1}^{n} x_i$.\n\n"
    "\\[ \\int_0^1 f(x)\\,dx = \\frac{a}{b} \\]\n"
)


@pytest.mark.skipif(not _type_ready(), reason="xelatex or TeX Gyre Pagella is not installed")
@pytest.mark.skipif(
    subprocess.run(["kpsewhich", "texgyrepagella-math.otf"], capture_output=True, text=True).stdout.strip() == "",
    reason="TeX Gyre Pagella Math is not installed",
)
@pytest.mark.parametrize("template_id", ["document-shell", "fulldoc"])
def test_body_math_is_pagella_math_not_computer_modern(tmp_path, template_id):
    """ENDLEAF-R88-MATH: inline and display math set in Pagella Math."""
    names, raw = _compile_fonts(tmp_path, template_id, _MATH_BODY, template_id)
    assert any("pagellamath" in n for n in names), raw
    assert any(n.startswith("texgyrepagella") and "math" not in n for n in names), raw
    _assert_no_computer_modern(names, raw)


@pytest.mark.skipif(not _type_ready(), reason="xelatex or TeX Gyre Pagella is not installed")
@pytest.mark.skipif(
    subprocess.run(["kpsewhich", "pgfplots.sty"], capture_output=True, text=True).stdout.strip() == "",
    reason="pgfplots is not installed",
)
def test_plots_tick_labels_stay_heros_with_pagella_math(tmp_path):
    """ENDLEAF-R59-TYPE under R88: tick digits are Heros, not Pagella Math or CM.

    The body has no sans text and no axis labels, so Heros can only come from
    the tick labels (math mode digits).
    """
    body = (
        "\\begin{tikzpicture}\n"
        "\\begin{axis}[xmin=0,xmax=4,ymin=-1,ymax=1,width=6cm,height=4cm]\n"
        "\\addplot[domain=0:4] {sin(deg(x))};\n"
        "\\end{axis}\n"
        "\\end{tikzpicture}\n"
    )
    names, raw = _compile_fonts(tmp_path, "plots", body, "plots")
    assert any(n.startswith("texgyreheros") for n in names), raw
    _assert_no_computer_modern(names, raw)


def test_type_stack_sets_pagella_math_and_keeps_r59():
    """ENDLEAF-R88-MATH / R59: static facts that do not need TeX."""
    text = _TYPE.read_text(encoding="utf-8")
    assert "\\usepackage{unicode-math}" in text
    assert "\\setmathfont{texgyrepagella-math.otf}" in text
    # unicode-math follows the text font setup.
    assert text.index("\\setmonofont") < text.index("\\usepackage{unicode-math}")
    assert "Body math is unchanged" not in text
    # R59: the Heros math family for pgfplots tick labels is still there.
    assert "\\DeclareSymbolFont{endleafsans}" in text
    assert "\\fam\\symendleafsans" in text


def test_image_installs_and_verifies_pagella_math():
    """ENDLEAF-R88-IMAGE: the package is named in the apt list, not left to Recommends."""
    dockerfile = (_ROOT / "container/Dockerfile.endleaf").read_text(encoding="utf-8")
    assert re.search(r"^\s+fonts-texgyre-math \\$", dockerfile, re.M)
    assert "kpsewhich texgyrepagella-math.otf;" in dockerfile
    assert "texlive-fonts-extra" not in dockerfile
    package_set = (_ROOT / "colophon/package_set.txt")
    if package_set.is_file():
        assert "unicode-math" not in package_set.read_text(encoding="utf-8")
