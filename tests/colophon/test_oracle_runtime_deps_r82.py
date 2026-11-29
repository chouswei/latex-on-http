# Copyright (C) 2026 Inkmirage (Endleaf render worker modifications)
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Oracle libraries are test/CI-only, not worker runtime dependencies."""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_ORACLE = ("pdfminer-six", "shapely", "scipy")
# Pulled only by the oracle group; must not appear on a runtime sync either.
_ORACLE_TRANSITIVE = _ORACLE + ("numpy",)


def _requirement_name(entry: str) -> str:
    return re.split(r"[\s<>=\[(]", entry, maxsplit=1)[0].strip().lower()


def test_oracle_libraries_are_not_project_dependencies():
    data = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime = {_requirement_name(item) for item in data["project"]["dependencies"]}
    assert not set(_ORACLE_TRANSITIVE) & runtime
    group = {_requirement_name(item) for item in data["dependency-groups"]["oracle"]}
    assert set(_ORACLE) <= group
    # Default groups stay just dev; a default oracle group would install on `uv sync`.
    default = data.get("tool", {}).get("uv", {}).get("default-groups")
    if default is not None:
        assert "oracle" not in default
    text = (_ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    assert "pymupdf" not in text and "fitz" not in text


def test_runtime_uv_export_excludes_oracle_libraries():
    if shutil.which("uv") is None:
        return
    exported = subprocess.check_output(
        ["uv", "export", "--no-dev", "--no-emit-project", "--frozen"],
        cwd=_ROOT,
        text=True,
    ).lower()
    for name in _ORACLE_TRANSITIVE:
        assert name not in exported, exported
