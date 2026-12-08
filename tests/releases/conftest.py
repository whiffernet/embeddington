"""Fixtures shared by every multi-release engine test.

The autouse guard points ``EMBEDDINGTON_HOME`` at a temp dir so no test here can touch the
real state dir.
"""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_embeddington_home(tmp_path, monkeypatch):
    """Point EMBEDDINGTON_HOME at tmp_path for every test under tests/releases/."""
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path))
    return tmp_path


class FakeFetcher:
    """Maps URL -> bytes; raises FileNotFoundError (as HttpFetcher does for a 404)."""

    def __init__(self, urls):
        self._urls = urls
        self.requested = []

    def get(self, url):
        self.requested.append(url)
        if url not in self._urls:
            raise FileNotFoundError(url)
        return self._urls[url]

    def download(self, url, dest):
        data = self.get(url)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return dest


@pytest.fixture
def fake_fetcher_cls():
    """The FakeFetcher class, for tests that build their own URL map."""
    return FakeFetcher
