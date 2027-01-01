"""Docs that named a version nobody kept current, and a server that writes: neither comes back.

The version is the git tag that a merge to main gets (issue #70). The lexical index is built by
the install and the updates, never by the MCP server (issue #71).
"""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHAPES = (ROOT / "mcp" / "RESPONSE_SHAPES.md").read_text(encoding="utf-8")


def test_the_package_does_not_claim_a_version():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["version"] == "0.0.0"


def test_the_contract_does_not_claim_a_version():
    intro = SHAPES.split("\n---\n", 1)[0]
    assert "Current as of" not in intro and "git tag" in intro
    assert not re.search(r"v0\.\d{2,}\.\d+", intro)


def test_the_contract_names_who_builds_the_lexical_index_and_the_way_to_repair_it():
    section = SHAPES.split("index lifecycle:**", 1)[1].split("\n---\n", 1)[0]
    assert "never writes" in section and "embeddington-consume ensure-index" in section


def test_nothing_refers_to_the_servers_retired_index_build():
    files = [*(ROOT / "consumer").rglob("*.py"), *(ROOT / "mcp").glob("*.*")]
    text = {p: p.read_text(encoding="utf-8") for p in files if p.suffix in {".py", ".md"}}
    assert len(text) > 20
    assert [p.name for p, said in text.items() if re.search(r"\bensure_chunk_text\b", said)] == []
