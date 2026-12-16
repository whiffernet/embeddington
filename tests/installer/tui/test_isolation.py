"""Textual must never reach the MCP server's environment."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_mcp_requirements_never_mention_textual():
    files = list((ROOT / "mcp").glob("requirements*.txt"))
    pyproject = ROOT / "mcp" / "pyproject.toml"
    if pyproject.exists():
        files.append(pyproject)
    assert files, "expected at least one mcp requirements file"
    for f in files:
        assert "textual" not in f.read_text().lower(), f


def test_textual_is_in_setup_and_dev_extras():
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
        "optional-dependencies"
    ]
    for name in ("setup", "dev"):
        assert "textual>=8.2,<9" in extras[name], name
