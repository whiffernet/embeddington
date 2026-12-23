"""The search model's container trusts a company certificate only when it was given one."""

import importlib.util
import ssl
from pathlib import Path

from tests.installer.company_network import make_authority

REPO = Path(__file__).resolve().parents[2]
EMBED = REPO / "consumer" / "embed"


def _module():
    spec = importlib.util.spec_from_file_location("embed_company_ca", EMBED / "company_ca.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_with_no_certificate_nothing_changes(tmp_path):
    (tmp_path / "README.md").write_text("nothing here")
    env = {}
    assert _module().trust(tmp_path, tmp_path / "bundle.pem", env) is False
    assert env == {} and not (tmp_path / "bundle.pem").exists()


def test_a_certificate_is_added_to_the_public_ones(tmp_path):
    public, _ = make_authority(tmp_path, "Public Root")
    given = tmp_path / "ca"
    given.mkdir()
    company, _ = make_authority(given, "Example Root")
    company.write_text(company.read_text().rstrip("\n"))  # a file with no last newline
    env, bundle = {}, tmp_path / "bundle.pem"
    assert _module().trust(given, bundle, env, public=public) is True
    assert env == {"SSL_CERT_FILE": str(bundle)}
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(bundle)
    names = {dict(x[0] for x in ca["subject"])["commonName"] for ca in context.get_ca_certs()}
    assert names == {"Public Root", "Example Root"}


def test_the_model_is_loaded_after_the_certificates_are_in_place():
    lines = (EMBED / "app.py").read_text().splitlines()
    trust = next(i for i, line in enumerate(lines) if line.startswith("company_ca.trust("))
    model = next(i for i, line in enumerate(lines) if "import SentenceTransformer" in line)
    assert trust < model


def test_the_image_copies_the_certificates_after_every_slow_layer():
    """Copied any earlier, one new file would make everyone download the torch layer again."""
    steps = [
        line for line in (EMBED / "Dockerfile").read_text().splitlines()
        if line.startswith(("RUN", "COPY"))
    ]  # fmt: skip
    assert steps[-1].startswith("COPY ca/") and "company_ca.py" in steps[-2]
    assert (EMBED / "ca" / "README.md").exists()  # git keeps no empty folder; COPY needs one


def test_git_never_takes_a_certificate():
    import subprocess

    done = subprocess.run(
        ["git", "check-ignore", "-q", "consumer/embed/ca/company.pem"], cwd=REPO, check=False
    )
    assert done.returncode == 0
