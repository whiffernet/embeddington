"""The cards for recorded failures, and what approving one of a release's two choices does.

A recorded failure is read back with the module its error came from, so a store client's
``ConnectionError`` is never shown as a failed download; a class matched by name must be one of
the engine's own errors. Approving the drop or the re-add of a release withdraws the other one
still waiting for it (R36). Every store is a fake (``tests.releases.fixtures.Stack``).
"""

import pytest

from consumer.releases import state as state_mod
from installer.engine import pending, release_cards
from tests.installer.engine.test_release_changes import sized_stack, use


class LexicalIndexError(Exception):
    """Not the engine's: a third-party error that happens to share an engine error's name."""


class ConnectionError(Exception):  # noqa: A001 - shadows on purpose: a store client's own
    """A store client's error named like the standard one."""


ConnectionError.__module__ = "requests.exceptions"


# --- a name match needs an engine error ---


def test_a_name_match_needs_an_embeddington_error():
    assert release_cards.release_error(LexicalIndexError("boom")).code == "EMB-99"


def test_the_engines_own_named_errors_still_match_by_name():
    from consumer import lexical_index

    assert release_cards.release_error(lexical_index.LexicalIndexError("x")).code == "EMB-45"


# --- a recorded failure is read back with its module ---


@pytest.mark.parametrize(
    "name, module, code",
    [
        ("ConnectionError", "requests.exceptions", "EMB-99"),  # a store client's, not a download
        ("ConnectionError", None, "EMB-41"),  # an old record: the name is all there is
        ("ConnectionError", "builtins", "EMB-41"),
        ("URLError", "urllib.error", "EMB-41"),
        ("InstallBusy", "consumer.releases.errors", "EMB-94"),
        ("LexicalIndexError", "consumer.lexical_index", "EMB-45"),
        ("LexicalIndexError", "somebody.else", "EMB-99"),
        ("SnapshotChecksumError", "consumer.restore_ops", "EMB-42"),
        ("NoSuchError", "consumer.releases.errors", "EMB-99"),
    ],
)
def test_outcome_code_reads_the_recorded_module(name, module, code):
    assert release_cards.outcome_code(name, module) == code


def test_a_store_clients_connection_error_reads_the_same_live_and_recorded():
    err = ConnectionError("refused")
    live = release_cards.release_error(err).code
    recorded = release_cards.outcome_code(type(err).__name__, type(err).__module__)
    assert live == recorded == "EMB-99"


def test_releases_list_shows_the_code_its_recorded_module_gives(rig_list):
    rig, stack = rig_list
    current = state_mod.load(stack.state_dir)
    current.held["b"].last_update = {
        "at": "2026-12-08T03:00:00+00:00",
        "outcome": "failed",
        "applied": 0,
        "error_code": "ConnectionError",
        "error_module": "requests.exceptions",
        "message": "refused",
    }
    state_mod.save(stack.state_dir, current)

    doc = rig.run("releases", "list", "--json").doc

    b = next(h for h in doc["held"] if h["name"] == "b")
    assert b["last_update_code"] == "EMB-99"


@pytest.fixture
def rig_list(ctx_factory, monkeypatch, capfd, tmp_path):
    from tests.installer.engine.test_release_verbs import Rig

    rig = Rig(ctx_factory, monkeypatch, capfd, tmp_path)
    return rig, rig.held("a", "b")


# --- R36: approving one of a release's two choices withdraws the other ---


def _two_choices(ctx_factory, monkeypatch, tmp_path):
    stack = sized_stack(tmp_path, "a", "b")
    current = state_mod.load(stack.state_dir)
    for held in current.held.values():  # a re-add is only owed after an update asked for one
        held.last_update = {"at": "2026-12-08T03:00:00+00:00", "outcome": "needs-readd"}
    state_mod.save(stack.state_dir, current)
    use(monkeypatch, stack)
    ctx = ctx_factory()
    drop = pending.propose(ctx, "release-drop", {"release": "b"}, why="Beta is not current")
    readd = pending.propose(ctx, "release-readd", {"release": "b"}, why="its add did not finish")
    other = pending.propose(ctx, "release-readd", {"release": "a"}, why="its add did not finish")
    return stack, drop, readd, other


def test_approving_the_drop_withdraws_the_readd_of_the_same_release(
    ctx_factory, monkeypatch, tmp_path
):
    stack, drop, readd, other = _two_choices(ctx_factory, monkeypatch, tmp_path)
    person = ctx_factory(interactive=True, input_fn=lambda *_a: "y")

    assert pending.approve(person, drop.id).status == "applied"

    withdrawn = pending.get(person, readd.id)
    assert withdrawn.status == "withdrawn"
    assert withdrawn.result == f"withdrawn: {drop.id} (release-drop of b) was approved"
    assert pending.get(person, other.id).status == "pending"  # another release's: untouched
    assert [p.id for p in pending.list_proposals(person)] == [other.id]


def test_approving_the_readd_withdraws_the_drop_of_the_same_release(
    ctx_factory, monkeypatch, tmp_path
):
    stack, drop, readd, other = _two_choices(ctx_factory, monkeypatch, tmp_path)
    person = ctx_factory(interactive=True, input_fn=lambda *_a: "y")

    assert pending.approve(person, readd.id).status == "applied"

    assert pending.get(person, drop.id).status == "withdrawn"
    assert pending.get(person, other.id).status == "pending"


def test_a_withdrawn_choice_is_proposed_again_by_the_next_unattended_run(
    ctx_factory, monkeypatch, tmp_path
):
    """Withdrawn is not a person's no: skip_if_rejected leaves it out."""
    stack, drop, readd, _other = _two_choices(ctx_factory, monkeypatch, tmp_path)
    person = ctx_factory(interactive=True, input_fn=lambda *_a: "y")
    pending.approve(person, readd.id)

    again = pending.propose(
        ctx_factory(), "release-drop", {"release": "b"}, why="x", skip_if_rejected=True
    )

    assert again.status == "pending" and again.id != drop.id


# --- the MCP is told when the install holds releases, and when it no longer does ---


def test_a_migrate_tells_the_mcp_no_release_is_legacy_and_its_undo_takes_that_back(
    ctx_factory, monkeypatch, capfd, tmp_path
):
    from tests.installer.engine.test_release_verbs import Rig

    rig = Rig(ctx_factory, monkeypatch, capfd, tmp_path)
    rig.legacy()
    mcp_env = tmp_path / "repo" / "mcp" / ".env"
    mcp_env.parent.mkdir(parents=True)
    mcp_env.write_text("ARANGO_PASSWORD=CANARY-not-a-real-password\n")

    assert rig.run("releases", "migrate", interactive=True, answer="y").code == 0
    lines = mcp_env.read_text().splitlines()
    assert "EMBEDDINGTON_LEGACY_RELEASES=" in lines
    assert lines[0] == "ARANGO_PASSWORD=CANARY-not-a-real-password"

    assert rig.run("releases", "migrate", "--undo", interactive=True, answer="y").code == 0
    lines = mcp_env.read_text().splitlines()
    assert not any(line.startswith("EMBEDDINGTON_LEGACY_RELEASES=") for line in lines)
    assert lines[0] == "ARANGO_PASSWORD=CANARY-not-a-real-password"


def test_a_migrate_that_stops_after_an_add_already_tells_the_mcp_and_the_next_run(
    ctx_factory, monkeypatch, capfd, tmp_path
):
    """Minor 4: as a fresh install does after each add (R91), a migrate records the KG schema
    and that releases are held as soon as one release is added, not only when it finishes:
    one that stops after its first add leaves stores whose data carries release tags."""
    import urllib.error

    from tests.installer.engine.test_release_verbs import Rig

    rig = Rig(ctx_factory, monkeypatch, capfd, tmp_path)
    rig.legacy()
    repo = tmp_path / "repo"
    for folder in ("mcp", "consumer"):
        (repo / folder).mkdir(parents=True, exist_ok=True)
    real = rig.stack.recorder.download

    def b_offline(client, tag, asset, dest, sha256):
        if "feed-b" in asset or tag.startswith("b-"):
            raise urllib.error.URLError("offline")
        return real(client, tag, asset, dest, sha256)

    rig.stack.recorder.download = b_offline
    res = rig.run("releases", "migrate", "--json", interactive=True, answer="y")

    assert res.code == 1 and res.doc["error"]["code"] == "EMB-96", res.doc
    assert set(rig.state().held) == {"a"}  # a was added, b wasn't
    assert "EMBEDDINGTON_LEGACY_RELEASES=" in (repo / "mcp" / ".env").read_text().splitlines()
    for env in (repo / "mcp" / ".env", repo / "consumer" / ".env"):
        assert "EMBEDDINGTON_KG_SCHEMA=v3" in env.read_text().splitlines(), env
