# Contributing

> _"Mark it zero."_

Back to the [README](README.md).

## Run the tests

There are **two** suites, and they run from different directories. This isn't an oversight —
the MCP server's tests need `mcp/` as pytest's rootdir, because the repo has a directory
named `mcp/` that would otherwise shadow the official `mcp` SDK package it imports.

The main suite, from the repo root:

```bash
# run from: repo root
pip install -e ".[dev]"
pytest
```

The MCP server's suite, from `mcp/`:

```bash
# run from: mcp/
cd mcp
pip install -r requirements-dev.txt
pytest
cd ..
```

Both suites play the machine. The one test that installs embeddington for real, searches it,
updates it and uninstalls it is `scripts/ci_full_install.py`. It ends by deleting
embeddington's data, so it runs on GitHub's own runners and refuses every other machine.

## Changing the README

The README is a landing page of 300 lines or fewer (a test holds it there); reference
material lives in its own page under `docs/`. A pull request that changes a feature checks
the README for what the feature replaced, so the old text goes, and for anything now said
twice, in the README or between the README and `docs/`. The pull request says what it found.
