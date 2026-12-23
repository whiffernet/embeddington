"""The company certificate (issue 222): found, named and saved, and never more than one.

The TLS here is real: see `tests.installer.company_network`.
"""

import ssl

import pytest

from installer import company_ca
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.company_network import make_authority, signed_by
from tests.installer.conftest import FakeRun


@pytest.fixture
def network(tmp_path, monkeypatch):
    """This computer's network re-signs HTTPS with "Example Root"."""
    folder = tmp_path / "network"
    folder.mkdir()
    authority = make_authority(folder, "Example Root")
    with signed_by(folder, authority) as connect:
        monkeypatch.setattr(company_ca, "_connect", connect)
        yield authority[0]


def _keychain(*paths):
    """A `security find-certificate` that prints these certificates."""
    return FakeRun([RunResult(0, "".join(p.read_text() for p in paths), "")])


def test_a_mac_finds_the_one_authority_that_signs_this_networks_traffic(network, tmp_path):
    other, _ = make_authority(tmp_path, "Another Root", "Other Corp")
    run = _keychain(other, network, network)
    found = company_ca.find(run, "darwin")
    assert (found.name, found.organization) == ("Example Root", "Example Corp")
    assert found.pem.split() == network.read_text().split()
    assert run.calls[0]["cmd"] == [
        "security", "find-certificate", "-a", "-p", "/Library/Keychains/System.keychain",
    ]  # fmt: skip


def test_linux_looks_where_an_administrator_puts_certificates(network, tmp_path, monkeypatch):
    shared = tmp_path / "ca-certificates" / "corp"
    shared.mkdir(parents=True)
    (shared / "root.crt").write_text(network.read_text())
    (shared / "notes.txt").write_bytes(b"\xff\xfe not a certificate")
    monkeypatch.setattr(
        company_ca, "LINUX_FOLDERS", (tmp_path / "ca-certificates", tmp_path / "no")
    )
    assert company_ca.find(FakeRun(), "linux").name == "Example Root"


def test_a_file_can_be_given_and_is_checked_the_same_way(network, tmp_path):
    assert company_ca.find(FakeRun(), "linux", file=str(network)).name == "Example Root"
    other, _ = make_authority(tmp_path, "Another Root")
    with pytest.raises(SetupError) as exc:
        company_ca.find(FakeRun(), "linux", file=str(other))
    assert exc.value.code == "EMB-37" and str(other) in exc.value.friendly
    with pytest.raises(SetupError) as exc:
        company_ca.find(FakeRun(), "linux", file=str(tmp_path / "missing.pem"))
    assert exc.value.code == "EMB-37" and "missing.pem" in exc.value.friendly


def test_no_certificate_that_fits_is_said_with_a_way_on(network, tmp_path):
    other, _ = make_authority(tmp_path, "Another Root")
    with pytest.raises(SetupError) as exc:
        company_ca.find(_keychain(other), "darwin")
    assert exc.value.code == "EMB-37" and "file=" in exc.value.fix


def test_a_network_that_cant_be_reached_is_not_blamed_on_the_certificate(tmp_path, monkeypatch):
    root, _ = make_authority(tmp_path, "Example Root")

    def refuse(_host):
        raise ConnectionRefusedError("no route")

    monkeypatch.setattr(company_ca, "_connect", refuse)
    with pytest.raises(SetupError) as exc:
        company_ca.find(_keychain(root), "darwin")
    assert exc.value.code == "EMB-37" and "reach" in exc.value.friendly


def test_saving_keeps_one_file_that_git_ignores_and_the_image_gets(network, tmp_path):
    found = company_ca.find(_keychain(network), "darwin")
    assert company_ca.saved(tmp_path) is None
    company_ca.save(tmp_path, found)
    folder = tmp_path / "consumer" / "embed" / "ca"
    assert [p.name for p in folder.iterdir()] == ["company.pem"]
    assert ssl.PEM_cert_to_DER_cert(company_ca.saved(tmp_path)) == ssl.PEM_cert_to_DER_cert(
        network.read_text()
    )


def test_what_was_saved_fits_until_the_network_proves_otherwise(network, tmp_path, monkeypatch):
    assert company_ca.still_fits(network.read_text())
    other, _ = make_authority(tmp_path, "Another Root")
    assert not company_ca.still_fits(other.read_text())

    def refuse(_host):
        raise ConnectionRefusedError("no route")

    monkeypatch.setattr(company_ca, "_connect", refuse)
    assert company_ca.still_fits(other.read_text())  # offline: nothing was proved
    assert not company_ca.still_fits("not a certificate")
