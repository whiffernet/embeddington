"""Trusting a company network's certificate, from the error to the approved change (#222).

The TLS is real (`tests.installer.company_network`); docker and the wizard's other steps
are stubbed.
"""

import dataclasses
import io
import json

import pytest
from rich.console import Console

from installer import cli, company_ca, errors
from installer.engine import bundle, changes, pending
from installer.engine.appliers import CompanyCertificate
from installer.engine.levels import Level
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.company_network import make_authority, signed_by
from tests.installer.conftest import FakeRun
from tests.installer.engine.test_apply import apply, box  # noqa: F401 - box is a fixture
from tests.installer.test_cli import ALL_GOOD, FRESH, Recorder, make_deps

KIND = "company-certificate"


class MacRun(FakeRun):
    """A Mac whose System keychain holds ``cert``."""

    def __init__(self, cert):
        super().__init__()
        self.cert = cert

    def __call__(self, cmd, **kwargs):
        result = super().__call__(cmd, **kwargs)
        return RunResult(0, self.cert.read_text(), "") if cmd[0] == "security" else result

    def ups(self):
        return [c for c in self.calls if c["cmd"][:3] == ["docker", "compose", "up"]]


@pytest.fixture
def mac(tmp_path, monkeypatch, ctx_factory):
    """A Mac on a re-signing network, with an install: ``mac(**ctx_kwargs) -> ctx``."""
    folder = tmp_path / "network"
    folder.mkdir()
    authority = make_authority(folder, "Example Root")

    def make(**kwargs):
        ctx = ctx_factory(platform="darwin", run=MacRun(authority[0]), **kwargs)
        (ctx.repo_root / "consumer").mkdir(parents=True, exist_ok=True)
        (ctx.repo_root / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARYPASS\n")
        return ctx

    with signed_by(folder, authority) as connect:
        monkeypatch.setattr(company_ca, "_connect", connect)
        yield make


def test_it_waits_for_a_person_and_names_the_certificate_first(mac):
    ctx = mac()
    assert changes.REGISTRY[KIND].level is Level.PREVIEW_FIRST
    preview = CompanyCertificate().preview(ctx, {})
    shown = "\n".join(preview.before)
    assert "Example Root" in shown and "Example Corp" in shown and "SHA-256" in shown
    assert "company.pem" in preview.undo
    assert "Example" not in preview.title  # titles go in the activity log
    assert company_ca.saved(ctx.repo_root) is None and ctx.run.ups() == []


def test_approving_saves_it_and_rebuilds_the_container(mac):
    ctx = mac(interactive=True, input_fn=lambda _p="": "y")
    proposal = pending.propose(ctx, KIND, {}, why="")
    done = pending.approve(ctx, proposal.id)
    assert done.status == "applied" and "Example" not in done.result
    assert "BEGIN CERTIFICATE" in company_ca.saved(ctx.repo_root)
    assert len(ctx.run.ups()) == 1 and "--build" in ctx.run.ups()[0]["cmd"]
    assert pending.propose(ctx, KIND, {}, why="").status == "applied"  # already in place


def test_a_no_changes_nothing(mac):
    ctx = mac(interactive=True, input_fn=lambda _p="": "")
    proposal = pending.propose(ctx, KIND, {}, why="")
    assert pending.approve(ctx, proposal.id).status == "pending"
    assert company_ca.saved(ctx.repo_root) is None and ctx.run.ups() == []


def test_a_failed_rebuild_says_the_certificate_is_already_saved(mac, monkeypatch):
    ctx = mac()

    def fail(*_a, **_k):
        raise SetupError("EMB-31", "docker compose up failed.", "Fix it.")

    monkeypatch.setattr("installer.stack.compose_up", fail)
    change = CompanyCertificate()
    change.preview(ctx, {})
    with pytest.raises(SetupError) as exc:
        change.apply(ctx, {})
    assert exc.value.code == "EMB-31" and "company.pem" in exc.value.friendly


def test_only_the_certificate_that_was_shown_is_ever_saved(mac, tmp_path):
    """The file is swapped between the person's review and the save."""
    ctx = mac()
    given = tmp_path / "given.pem"
    given.write_text(ctx.run.cert.read_text())
    params = {"file": str(given)}
    change = CompanyCertificate()
    change.preview(ctx, params)
    given.write_text(make_authority(tmp_path, "Another Root")[0].read_text())
    change.apply(ctx, params)
    assert company_ca.saved(ctx.repo_root).split() == ctx.run.cert.read_text().split()


def test_nothing_is_saved_without_a_review_in_the_same_approval(mac):
    ctx, change = mac(), CompanyCertificate()
    for shown_to in (None, mac()):  # never shown, or shown in another approval
        if shown_to is not None:
            change.preview(shown_to, {})
        with pytest.raises(SetupError) as exc:
            change.apply(ctx, {})
        assert exc.value.code == "EMB-72"
    assert company_ca.saved(ctx.repo_root) is None and ctx.run.ups() == []


@pytest.mark.parametrize("params", [{"value": "x"}, {"file": ""}, {"file": "a", "other": "b"}])
def test_other_params_are_refused(mac, params):
    with pytest.raises(SetupError) as exc:
        CompanyCertificate().preview(mac(), params)
    assert exc.value.code == "EMB-72"


def test_the_debug_bundle_doesnt_name_the_company(mac):
    ctx = mac()
    pending.propose(ctx, KIND, {}, why="")
    text = json.dumps(bundle.shareable_proposals(ctx))
    assert KIND in text and "Example" not in text and "SHA-256" not in text


# --- the wizard -------------------------------------------------------------------------


def _untrusted(times):
    """A wait_for_services that fails on the certificate this many times."""
    left = [times]

    def wait(_console):
        if left[0]:
            left[0] -= 1
            raise SetupError("EMB-36", "The search model can't download.", "Another network.")

    return wait


def _wizard(ctx, argv, times=1, answer=""):
    """Run the wizard with the production certificate step on ``ctx``'s machine."""
    rec = Recorder(state=ALL_GOOD if "--update" in argv else FRESH)
    deps = make_deps(rec)
    deps["wait_for_services"] = _untrusted(times)
    queue = cli._ProposalQueue(lambda: ctx)
    deps["propose"], deps["waiting"] = queue.propose, queue.waiting
    deps["trust_certificate"] = lambda console, assume_yes, input_fn: cli.trust_certificate(
        console, ctx, assume_yes=assume_yes, input_fn=input_fn, propose=deps["propose"]
    )
    raised, out = [], Console(file=io.StringIO(), width=200)
    code = cli.main(
        argv, console=out, deps=deps, input_fn=lambda _p="": answer, on_error=raised.append
    )
    return code, raised, out.file.getvalue(), rec


@pytest.mark.parametrize("argv", [[], ["--update"]])
def test_at_a_terminal_a_yes_carries_the_run_on(mac, argv):
    ctx = mac(interactive=True)
    code, raised, shown, _rec = _wizard(ctx, argv, answer="y")
    assert (code, raised) == (0, [])
    assert "Example Root" in shown and company_ca.saved(ctx.repo_root)


def test_at_a_terminal_a_no_stops_with_the_first_error(mac):
    ctx = mac(interactive=True)
    code, raised, _shown, _rec = _wizard(ctx, [], answer="")
    assert code == 1 and [e.code for e in raised] == ["EMB-36"]
    assert company_ca.saved(ctx.repo_root) is None


def test_unattended_it_is_left_for_a_person_and_nothing_is_trusted(mac):
    ctx = mac()
    code, raised, _shown, _rec = _wizard(ctx, ["--yes"], answer="y")
    waiting = pending.list_proposals(ctx)
    assert code == 1 and [p.kind for p in waiting] == [KIND]
    assert raised[0].code == "EMB-36" and f"embeddington approve {waiting[0].id}" in raised[0].fix
    assert company_ca.saved(ctx.repo_root) is None


def test_a_piped_yes_is_not_a_person(mac):
    """No --yes and no terminal: "y" on stdin must not approve anything."""
    ctx = mac(interactive=False)
    code, raised, _shown, _rec = _wizard(ctx, [], answer="y")
    waiting = pending.list_proposals(ctx)
    assert code == 1 and f"embeddington approve {waiting[0].id}" in raised[0].fix
    assert company_ca.saved(ctx.repo_root) is None


def test_it_is_offered_once_a_run(mac):
    """Trusted and still refused: say the error, don't ask again for ever."""
    code, raised, _shown, _rec = _wizard(mac(interactive=True), [], times=5, answer="y")
    assert code == 1 and [e.code for e in raised] == ["EMB-36"]


def test_with_no_certificate_to_offer_the_first_error_says_what_to_do(mac, tmp_path):
    ctx = mac(interactive=True)
    ctx.run.cert = make_authority(tmp_path, "Another Root")[0]
    code, raised, shown, _rec = _wizard(ctx, [], answer="y")
    assert code == 1 and [e.code for e in raised] == ["EMB-36"]
    assert "None of the certificates" in shown


def test_the_production_steps_offer_it(mac, monkeypatch):
    """The wiring itself, on the real `_production_deps`."""
    from types import SimpleNamespace

    ctx = mac(interactive=True)
    monkeypatch.setattr(cli, "_engine_context", lambda _root, _args, _run: ctx)
    deps = cli._production_deps(ctx.repo_root, SimpleNamespace(yes=False), ctx.run)
    assert deps["trust_certificate"](ctx.console, False, lambda _p="": "y") is True
    assert company_ca.saved(ctx.repo_root)


# --- the app's install ------------------------------------------------------------------


def test_the_apps_install_stops_for_a_person_not_as_failed(box, mac):  # noqa: F811
    b, ctx = box(platform="darwin", state=ALL_GOOD), mac()
    b.ctx.run.__class__ = MacRun
    b.ctx.run.cert = ctx.run.cert
    b.deps["wait_for_services"] = _untrusted(9)
    b.deps["trust_certificate"] = lambda *_a: False  # the wizard itself proposes nothing here
    doc = apply(b, "updates=off", "path_entry=no")
    assert (doc["exit_code"], doc["ok"], doc["errors"]) == (3, True, [])
    assert [p["id"].startswith(KIND) for p in doc["pending"]] == [True]
    assert any("run this again" in line for line in doc["receipt"])


def test_after_the_yes_the_apps_install_goes_on(box, mac):  # noqa: F811
    """The whole way on a real Mac: it stops, a person approves, **Continue install**.

    Continue sends the same answers again. By now the first run has written consumer/.env
    and started the containers, and no data is loaded: that is no install to update.
    """
    b, ctx = box(platform="darwin", state=FRESH), mac()
    b.ctx.run.__class__ = MacRun
    b.ctx.run.cert = ctx.run.cert
    answers, wait = ("updates=off", "path_entry=no"), b.deps["wait_for_services"]
    b.deps["wait_for_services"] = _untrusted(9)
    b.deps["trust_certificate"] = lambda *_a: False
    first = apply(b, *answers)
    assert first["exit_code"] == 3
    env_file = b.ctx.repo_root / "consumer" / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("ARANGO_ROOT_PASSWORD=CANARYPASS\n")
    yes = dataclasses.replace(b.ctx, interactive=True, input_fn=lambda _p="": "y")
    assert pending.approve(yes, first["pending"][0]["id"]).status == "applied"
    b.rec.state = dataclasses.replace(
        FRESH, env_present=True, containers_running=True, embed_running=True
    )
    b.deps["wait_for_services"] = wait

    second = apply(b, *answers)

    assert (second["exit_code"], second["errors"]) == (0, []), second["receipt"]
    assert "import" in b.rec.order


def test_the_apps_install_fails_as_before_when_there_is_none_to_offer(box, mac, tmp_path):  # noqa: F811
    b = box(platform="darwin", state=ALL_GOOD)
    mac()
    b.deps["wait_for_services"] = _untrusted(9)
    b.deps["trust_certificate"] = lambda *_a: False
    doc = apply(b, "updates=off", "path_entry=no")
    assert doc["exit_code"] == 1 and doc["errors"][0]["code"] == "EMB-36"
    assert doc["errors"][1]["code"] == "EMB-37" and doc["pending"] == []


def test_both_codes_are_registered():
    assert {"EMB-36", "EMB-37"} <= set(errors.CODES)
