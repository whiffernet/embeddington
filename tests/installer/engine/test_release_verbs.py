"""``embeddington releases``: list, add, drop, migrate, default and pin, through ``command.main``.

The engine context is a fake (``ctx_factory``) and ``release_changes.connect`` returns the fake
stores of a ``tests.releases.fixtures.Stack``, so no test reaches a network, a container runtime
or a real store. ``--json`` runs check the one-document rule the way ``test_json_purity`` does.
"""

import dataclasses
import json
from types import SimpleNamespace

import pytest

from consumer.releases import drop as drop_mod
from consumer.releases import errors as rel_errors
from consumer.releases import migrate as migrate_mod
from consumer.releases import state as state_mod
from consumer.releases.index import human_size
from installer import command
from installer.engine import cards, pending, release_cards, release_changes, release_verbs
from installer.engine.context import EngineContext
from installer.errors import SetupError
from installer.tui.bridge import Bridge
from tests.installer.engine.test_release_changes import (
    A_DOWNLOAD,
    B_DOWNLOAD,
    sized_index,
    sized_legacy,
    sized_stack,
    wiring,
)
from tests.releases import fixtures as fx

ALL = ("a", "b")


class Noisy:
    """Wrap a writer so every call prints to stdout first, as a chatty library would."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            print(f"noise from {name}")
            return attr(*args, **kwargs)

        return call


class Rig:
    """Runs ``embeddington <argv>`` on a fake context and a fake stack."""

    def __init__(self, ctx_factory, monkeypatch, capfd, tmp_path):
        self._make_ctx = ctx_factory
        self._mp = monkeypatch
        self._capfd = capfd
        self.root = tmp_path
        self.stack = None
        self.fakes = None
        self.noisy = False
        self.ctx = None
        monkeypatch.setattr(release_changes, "connect", self._connect)

    def _connect(self, ctx):
        w = wiring(self.stack, self.fakes)
        if self.noisy:
            w = dataclasses.replace(w, qdrant=Noisy(w.qdrant), arango=Noisy(w.arango))
        return w

    def held(self, *names):
        self.stack = sized_stack(self.root, *names)
        return self.stack

    def legacy(self):
        self.stack, self.fakes = sized_legacy(self.root)
        return self.stack

    def run(self, *argv, interactive=False, answer="", env=None):
        ctx = self._make_ctx(interactive=interactive, input_fn=lambda *_: answer, env=env)

        def production(cls, repo_root, *, assume_yes=False, json_mode=False):
            return dataclasses.replace(ctx, assume_yes=assume_yes)

        self._mp.setattr(EngineContext, "production", classmethod(production))
        self.ctx = ctx
        code = command.main(list(argv), input_fn=lambda *_: answer)
        out, err = self._capfd.readouterr()
        doc = json.loads(out) if "--json" in argv else None
        return SimpleNamespace(
            code=code, out=out, err=err, doc=doc, said=ctx.console.file.getvalue()
        )

    def state(self):
        return state_mod.load(self.stack.state_dir)

    def points_of(self, release):
        return sum(
            1 for p in self.stack.qclient.points.values() if p["payload"].get("release") == release
        )


@pytest.fixture
def rig(ctx_factory, monkeypatch, capfd, tmp_path):
    return Rig(ctx_factory, monkeypatch, capfd, tmp_path)


# --- list ---


def test_list_shows_held_and_offered_releases(rig):
    rig.held("a", "b")
    res = rig.run("releases", "list")
    assert res.code == 0 and res.out == ""
    said = res.said
    assert "follow-current" in said and "pinned" in said
    assert f"{rig.points_of('b')} points" in said
    assert human_size(A_DOWNLOAD) in said and human_size(B_DOWNLOAD) in said
    assert "current" in said and "updated" in said


def test_list_without_an_action_is_list(rig):
    rig.held("a")
    assert rig.run("releases").said == rig.run("releases", "list").said


def test_list_json_is_one_releases_document(rig):
    rig.held("a", "b")
    res = rig.run("releases", "list", "--json")
    assert res.code == 0
    doc = res.doc
    assert (doc["schema"], doc["kind"]) == (1, "releases")
    held = {h["name"]: h for h in doc["held"]}
    assert held["a"]["mode"] == "follow-current" and held["b"]["mode"] == "pinned"
    assert held["b"]["counts"]["points"] == rig.points_of("b")
    assert held["a"]["cursor"] and held["a"]["last_update"]["outcome"] == "added"
    assert held["a"]["incomplete"] is False
    offered = {o["name"]: o for o in doc["offered"]}
    assert offered["b"]["download_bytes"] == B_DOWNLOAD
    assert offered["b"]["download"] == human_size(B_DOWNLOAD)
    assert offered["a"]["status"] == "current" and offered["a"]["held"] is True
    assert doc["default"] == "current" and doc["searches"] == "a" and doc["newest"] == "a"


def test_list_says_when_the_data_of_a_held_release_is_gone(rig):
    """#266: "0 points" alone reads like a small release."""
    rig.held("a", "b")
    assert "is gone" not in rig.run("releases", "list").said
    points = rig.stack.qclient.points
    for key in [k for k, p in points.items() if p["payload"]["release"] == "b"]:
        del points[key]
    said = " ".join(rig.run("releases", "list").said.split())
    assert "The data of b is gone from your stores. Run: embeddington update" in said
    doc = rig.run("releases", "list", "--json").doc
    assert {h["name"]: h["emptied"] for h in doc["held"]} == {"a": False, "b": True}
    marker = state_mod.restoring_path(rig.stack.state_dir, "b")
    marker.write_text("{}\n")  # an add of it stopped: that has its own words
    assert "is gone" not in rig.run("releases", "list").said
    rig.stack.live.server_error = (503, "starting", 503)
    marker.unlink()
    doc = rig.run("releases", "list", "--json").doc
    assert {h["name"]: h["emptied"] for h in doc["held"]} == {"a": None, "b": None}


def test_list_flags_an_incomplete_release(rig):
    """R33: last_update.incomplete is shown as a badge."""
    rig.held("a", "b")
    current = rig.state()
    current.held["b"].last_update = {
        "at": fx.NOW,
        "outcome": "needs-readd",
        "applied": 0,
        "incomplete": True,
        "message": "the last add or re-add of b did not finish",
    }
    state_mod.save(rig.stack.state_dir, current)
    assert "incomplete" in rig.run("releases", "list").said
    doc = rig.run("releases", "list", "--json").doc
    assert {h["name"]: h["incomplete"] for h in doc["held"]} == {"a": False, "b": True}


def test_list_names_a_release_not_held_whose_add_left_partial_data(rig):
    """M7/R67: an add's marker on a release not held is partial data; a drop's is not."""
    rig.held("a")
    state_mod.restoring_path(rig.stack.state_dir, "b").write_text("{}\n")
    doc = rig.run("releases", "list", "--json").doc
    assert doc["partial"] == ["b"]
    assert "partial" in rig.run("releases", "list").said
    state_mod.restoring_path(rig.stack.state_dir, "b").write_text('{"op": "drop"}\n')
    assert rig.run("releases", "list", "--json").doc["partial"] == []


def test_list_shows_every_kept_backup_and_journal_with_path_and_size(rig):
    rig.held("a")
    folder = drop_mod.backups_dir(rig.stack.state_dir)
    backup = folder / "migrate-2026-12-01T00-00-00+00-00"
    backup.mkdir(parents=True)
    (backup / "backup.json").write_bytes(b"x" * 1_500_000)
    journal = folder / "drop-b-2026-12-02T00-00-00+00-00-rolled-back.jsonl.zst"
    journal.write_bytes(b"y" * 2_500_000)
    kept = folder / "drop-c-2026-12-03T00-00-00+00-00.jsonl.zst"
    kept.write_bytes(b"z" * 700_000)
    doc = rig.run("releases", "list", "--json").doc
    found = {k["path"]: k for k in doc["kept"]}
    assert set(found) == {str(backup), str(journal), str(kept)}
    assert found[str(backup)]["bytes"] == 1_500_000 and found[str(backup)]["size"] == "2 MB"
    assert found[str(journal)]["bytes"] == 2_500_000
    said = rig.run("releases", "list").said
    for path in found:
        assert path in said


def test_list_maps_a_failed_update_to_its_card_code(rig):
    rig.held("a", "b")
    current = rig.state()
    current.held["b"].last_update = {
        "at": fx.NOW,
        "outcome": "failed",
        "applied": 0,
        "error_code": "URLError",
        "message": "name resolution failed",
    }
    state_mod.save(rig.stack.state_dir, current)
    said = rig.run("releases", "list").said
    assert "failed" in said and "EMB-41" in said
    doc = rig.run("releases", "list", "--json").doc
    held = {h["name"]: h for h in doc["held"]}
    assert held["b"]["last_update_code"] == "EMB-41"


def test_list_with_no_release_held_yet_says_so(rig):
    """R75: a migrate saves a state holding nothing before its first add."""
    rig.legacy()
    state_mod.save(rig.stack.state_dir, state_mod.ReleaseState(migrate_backup="migrate-x"))
    res = rig.run("releases", "list")
    assert res.code == 0
    assert "no release is held yet" in res.said.lower() and "None" not in res.said
    assert "same embeddington releases migrate" in res.said and "--releases" in res.said
    doc = rig.run("releases", "list", "--json").doc
    assert doc["held"] == [] and doc["searches"] is None and doc["migrate_unfinished"] is True


def _drop_left_incomplete(rig, *, message):
    rig.held("a", "b")
    rig.stack.index = sized_index(drop=("b",))
    state_mod.restoring_path(rig.stack.state_dir, "b").write_text('{"op": "drop"}\n')
    if message:
        current = rig.state()
        current.held["b"].last_update = {
            "at": fx.NOW,
            "outcome": "not-offered",
            "applied": 0,
            "incomplete": True,
            "message": message,
        }
        state_mod.save(rig.stack.state_dir, current)


def test_the_incomplete_badge_names_the_command_and_not_only_what_the_engine_said(rig):
    """R75: a drop marker on a release no longer offered is finished by dropping it again."""
    said = (
        "the last drop of b did not finish and this release is no longer offered; its data is "
        "incomplete until it is dropped again"
    )
    _drop_left_incomplete(rig, message=said)
    res = rig.run("releases", "list")
    note = (
        "its last drop didn't finish and it is no longer offered: drop it again "
        "(embeddington releases drop b)"
    )
    assert note in res.said and "add it again" not in res.said
    doc = rig.run("releases", "list", "--json").doc
    assert {h["name"]: h["incomplete_note"] for h in doc["held"]}["b"] == note


def test_the_incomplete_badge_without_a_message_follows_the_marker(rig):
    _drop_left_incomplete(rig, message=None)
    res = rig.run("releases", "list")
    assert "drop it again (embeddington releases drop b)" in res.said
    assert "add it again" not in res.said


@pytest.mark.parametrize(
    ("marker", "offered", "says"),
    [
        ("{}", True, "add it again (embeddington releases add b)"),
        ("{}", False, "drop it (embeddington releases drop b)"),
        ('{"op": "drop"}', True, "drop it again (embeddington releases drop b) or add it again"),
    ],
    ids=["add-offered", "add-retired", "drop-offered"],
)
def test_the_incomplete_badge_names_a_command_that_finishes_it(rig, marker, offered, says):
    rig.held("a", "b")
    if not offered:
        rig.stack.index = sized_index(drop=("b",))
    state_mod.restoring_path(rig.stack.state_dir, "b").write_text(marker + "\n")
    assert says in rig.run("releases", "list").said


def test_list_on_a_single_release_install_says_to_migrate(rig):
    rig.legacy()
    res = rig.run("releases", "list")
    assert res.code == 0
    assert "embeddington releases migrate" in res.said
    doc = rig.run("releases", "list", "--json").doc
    assert doc["install"] == "single-release" and doc["held"] == []


@pytest.mark.parametrize("kind", ["releases", "single-release", "none"])
def test_the_app_and_the_list_say_the_same_kind_of_install(rig, kind):
    if kind == "single-release":
        rig.legacy()
    else:
        rig.held(*(["a"] if kind == "releases" else []))
    assert rig.run("releases", "list", "--json").doc["install"] == kind
    assert Bridge(rig.ctx).release_state()["install"] == kind
    assert release_verbs.install_kind(rig.ctx, rig.state()) == kind


def _offline(rig, monkeypatch):
    """The release index can't be read (no network); the local stores still answer."""
    import urllib.error

    def no_network(_ctx):
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(release_changes, "connect", no_network)
    monkeypatch.setattr(
        release_changes,
        "connect_stores",
        lambda _ctx: (fx.ENDPOINTS, rig.stack.qdrant, rig.stack.arango),
        raising=False,  # so the RED run (before connect_stores existed) failed on behaviour
    )


def test_list_offline_shows_what_the_last_update_saved(rig, monkeypatch):
    """I6: the audit verb works on a plane: the offered list is the one the last update
    published (offered.json), and the line says so."""
    rig.held("a", "b")
    _offline(rig, monkeypatch)

    res = rig.run("releases", "list", "--json")

    assert res.code == 0, res.doc
    doc = res.doc
    assert doc["offered_from"] == "last-update" and "last update" in doc["offered_note"]
    assert [(o["name"], o["held"]) for o in doc["offered"]] == [("a", True), ("b", True)]
    assert doc["offered"][0]["download_bytes"] is None  # sizes come only from the index
    held = {h["name"]: h for h in doc["held"]}
    assert held["b"]["counts"]["points"] == rig.points_of("b")
    assert (doc["searches"], doc["newest"]) == ("a", "a")
    said = rig.run("releases", "list").said
    assert "from the last update" in said and "  b  " in said


def test_list_offline_with_no_saved_list_never_advises_dropping_an_unfinished_add(rig, monkeypatch):
    """With no index and no offered.json, what is offered is unknown: an add that didn't
    finish is advised to be added again (harmless), never to be dropped (which would remove
    data the feed may not offer again)."""
    rig.held("a", "b")
    state_mod.restoring_path(rig.stack.state_dir, "b").write_text('{"op": "add"}\n')
    (rig.stack.state_dir / "releases" / "offered.json").unlink(missing_ok=True)
    _offline(rig, monkeypatch)

    doc = rig.run("releases", "list", "--json").doc

    assert doc["offered"] == [] and "no update has saved one" in doc["offered_note"]
    note = {h["name"]: h["incomplete_note"] for h in doc["held"]}["b"]
    assert "embeddington releases add b" in note and "drop" not in note


def test_list_with_the_index_marks_its_offered_list_as_the_index(rig):
    rig.held("a")
    doc = rig.run("releases", "list", "--json").doc
    assert (doc["offered_from"], doc["offered_note"]) == ("index", None)
    assert all(h["counts_unknown"] is False for h in doc["held"])


def test_list_marks_counts_unknown_when_a_store_does_not_answer(rig, monkeypatch):
    """I6: a store that is down hides only the counts, not the whole list."""
    rig.held("a", "b")
    calls = []

    def down(_release):
        calls.append(_release)
        raise ConnectionError("connection refused")

    monkeypatch.setattr(rig.stack.qdrant, "count_points_in_release", down)

    res = rig.run("releases", "list", "--json")

    assert res.code == 0, res.doc
    for h in res.doc["held"]:
        assert h["counts_unknown"] is True
        assert h["counts"] == {"points": None, "entities": None, "edges": None}
    assert "ConnectionError" in res.doc["counts_note"]
    assert len(calls) == 1  # one store that doesn't answer isn't asked again per release
    said = rig.run("releases", "list").said
    assert "counts unknown" in said and "None points" not in said


def test_list_works_when_the_stores_may_be_somebody_elses(rig, monkeypatch):
    """It writes nothing, so it still lists; it only won't count another server's data."""
    from installer import port_owner

    def refuses(*_a):
        raise SetupError("EMB-24", "The Qdrant on port 6333 isn't this install's.", "Close it.")

    rig.held("a", "b")
    asked = []
    monkeypatch.setattr(port_owner, "require_ours", refuses)
    monkeypatch.setattr(rig.stack.qdrant, "count_points_in_release", asked.append)

    res = rig.run("releases", "list", "--json")

    assert res.code == 0, res.doc
    assert [h["counts_unknown"] for h in res.doc["held"]] == [True, True] and asked == []
    assert "EMB-24" in res.doc["counts_note"] and "Close it." in res.doc["counts_note"]
    assert res.doc["offered_from"] == "index"


def test_list_names_the_releases_an_interrupted_install_still_has_to_add(rig):
    """I6/R84: status names them, and so does list (a held name left on the record isn't)."""
    from installer import pending_adds

    rig.held("a")
    pending_adds.write(rig.stack.state_dir, ["a", "b"])

    doc = rig.run("releases", "list", "--json").doc
    assert doc["pending_adds"] == ["b"]
    said = rig.run("releases", "list").said
    assert "Still to add: b" in said and "embeddington releases drop" in said


def test_list_on_a_damaged_state_file_is_emb92(rig):
    rig.held("a")
    state_mod.state_path(rig.stack.state_dir).write_text("{not json")
    res = rig.run("releases", "list", "--json")
    assert res.code == 1
    assert (res.doc["kind"], res.doc["error"]["code"]) == ("releases", "EMB-92")


# --- add ---


def test_add_dry_run_prints_the_preview_and_changes_nothing(rig):
    rig.held("a")
    before, calls = rig.stack.snapshot(), len(rig.stack.recorder.calls)
    res = rig.run("releases", "add", "b", "--dry-run")
    assert res.code == 0
    assert human_size(B_DOWNLOAD) in res.said and "nothing was changed" in res.said.lower()
    assert rig.stack.snapshot() == before
    assert pending.list_proposals(rig.ctx) == []
    assert rig.stack.recorder.calls[calls:] == []  # nothing downloaded, restored or merged


def test_add_dry_run_json(rig):
    rig.held("a")
    before = rig.stack.snapshot()
    res = rig.run("releases", "add", "b", "--dry-run", "--json")
    assert res.code == 0
    doc = res.doc
    assert (doc["kind"], doc["action"], doc["change"]) == ("release-change", "add", "release-add")
    assert (doc["route"], doc["status"]) == ("dry-run", "previewed")
    assert doc["preview"]["undo"] == "embeddington releases drop b"
    assert rig.stack.snapshot() == before


def test_add_unattended_queues_a_pending_change_and_exits_3(rig):
    rig.held("a")
    res = rig.run("releases", "add", "b", "--json")
    assert res.code == 3
    [proposal] = pending.list_proposals(rig.ctx)
    assert (proposal.kind, proposal.params) == ("release-add", {"release": "b"})
    assert (res.doc["route"], res.doc["status"]) == ("queue", "pending")
    assert res.doc["proposal_id"] == proposal.id
    assert "b" not in rig.state().held


def test_add_inside_claude_code_queues_even_at_a_terminal(rig):
    rig.held("a")
    res = rig.run("releases", "add", "b", interactive=True, answer="y", env={"CLAUDECODE": "1"})
    assert res.code == 3
    assert "b" not in rig.state().held
    assert "embeddington approve" in res.said


def test_add_with_yes_at_a_terminal_still_waits_for_a_person(rig):
    """--yes never approves a preview-first change: it waits in Pending, as settings does."""
    rig.held("a")
    res = rig.run("releases", "add", "b", "--yes", interactive=True, answer="y")
    assert res.code == 3
    assert "b" not in rig.state().held


def test_add_at_a_terminal_applies_on_yes_and_prints_progress(rig):
    rig.held("a")
    res = rig.run("releases", "add", "b", interactive=True, answer="y")
    assert res.code == 0, res.said
    held = rig.state().held
    assert held["b"].mode == "pinned"
    assert rig.points_of("b") > 0
    said = res.said.lower()
    assert "downloading" in said and "merging" in said
    [proposal] = pending.list_proposals(rig.ctx, include_resolved=True)
    assert proposal.status == "applied"


def test_add_at_a_terminal_left_waiting_on_no(rig):
    rig.held("a")
    res = rig.run("releases", "add", "b", interactive=True, answer="n")
    assert res.code == 3
    assert "b" not in rig.state().held


def test_add_json_at_a_terminal_reports_the_result(rig):
    rig.held("a")
    res = rig.run("releases", "add", "b", "--json", interactive=True, answer="y")
    assert res.code == 0
    doc = res.doc
    assert (doc["route"], doc["status"]) == ("confirm", "applied")
    assert "b" in doc["result"] and doc["warnings"] == []


def test_an_index_warning_is_a_success_with_a_warning_not_a_card(rig):
    """R68: an index step that fails after the save is a warning on a finished add."""
    from consumer import lexical_index

    stack = rig.held("a")

    def failing():
        raise lexical_index.LexicalIndexError("qdrant said no")

    stack.recorder.ensure_lexical_index = failing
    res = rig.run("releases", "add", "b", "--json", interactive=True, answer="y")
    assert res.code == 0
    assert res.doc["status"] == "applied" and "error" not in res.doc
    assert len(res.doc["warnings"]) == 1 and "keyword search" in res.doc["warnings"][0]
    assert "b" in rig.state().held
    human = rig.run("releases", "list").said  # still a held, whole release
    assert "incomplete" not in human
    assert cards.recent_cards(rig.ctx.state_dir()) == []


def _lexical_fails(stack):
    from consumer import lexical_index

    def failing():
        raise lexical_index.LexicalIndexError("qdrant said no")

    stack.recorder.ensure_lexical_index = failing


def test_a_readd_with_an_index_warning_is_a_success_with_a_warning(rig):
    """R68/R72: readd's warnings show as for add."""
    stack = rig.held("a", "b")
    state_mod.restoring_path(stack.state_dir, "b").write_text("{}\n")
    _lexical_fails(stack)
    res = rig.run("releases", "add", "b", "--json", interactive=True, answer="y")
    assert res.code == 0, res.doc
    assert res.doc["change"] == "release-readd" and res.doc["status"] == "applied"
    assert len(res.doc["warnings"]) == 1 and "keyword search" in res.doc["warnings"][0]
    assert cards.recent_cards(rig.ctx.state_dir()) == []


@pytest.mark.parametrize("held", [("a", "b"), ("a",)], ids=["held", "not-held"])
def test_the_unfinished_add_cards_command_finishes_the_add(rig, held):
    """R72: the EMB-96 card's exact command works: a held release goes through
    ReleaseReadd.apply, one not held through the add, and either ends whole."""
    rig.held(*held)
    state_mod.restoring_path(rig.stack.state_dir, "b").write_text("{}\n")
    card = release_cards.release_error(rel_errors.UnfinishedAdd("b"))
    assert card.fix_command == "embeddington releases add b"
    res = rig.run(*card.fix_command.split()[1:], "--json", interactive=True, answer="y")
    assert res.code == 0, res.doc
    assert res.doc["change"] == ("release-readd" if "b" in held else "release-add")
    assert res.doc["status"] == "applied"
    assert "b" in rig.state().held and rig.points_of("b") > 0
    assert not state_mod.restoring_path(rig.stack.state_dir, "b").exists()


def test_add_of_a_release_already_held_is_already_done(rig):
    rig.held("a", "b")
    res = rig.run("releases", "add", "b", "--json")
    assert res.code == 0
    assert (res.doc["route"], res.doc["status"]) == ("already-done", "already done")
    assert pending.list_proposals(rig.ctx) == []


def test_add_of_a_held_release_whose_add_did_not_finish_is_a_readd(rig):
    rig.held("a", "b")
    state_mod.restoring_path(rig.stack.state_dir, "b").write_text("{}\n")
    res = rig.run("releases", "add", "b", "--json")
    assert res.code == 3
    [proposal] = pending.list_proposals(rig.ctx)
    assert (proposal.kind, proposal.params) == ("release-readd", {"release": "b"})


def test_add_on_a_single_release_install_is_emb49(rig):
    rig.legacy()
    res = rig.run("releases", "add", "b", "--json")
    assert res.code == 1
    assert (res.doc["kind"], res.doc["error"]["code"]) == ("release-change", "EMB-49")
    assert "embeddington releases migrate" in res.doc["error"]["fix"]
    assert pending.list_proposals(rig.ctx) == []
    human = rig.run("releases", "add", "b")
    assert human.code == 1 and "EMB-49" in human.said


def test_add_of_a_release_not_offered_is_emb46(rig):
    rig.held("a")
    res = rig.run("releases", "add", "zz", "--json")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-46"
    assert cards.recent_cards(rig.ctx.state_dir())[0]["code"] == "EMB-46"


# --- drop ---


def test_drop_dry_run_prints_the_preview_and_changes_nothing(rig):
    rig.held("a", "b")
    before = rig.stack.snapshot()
    res = rig.run("releases", "drop", "b", "--dry-run")
    assert res.code == 0
    assert "journal" in res.said and "embeddington releases add b (a fresh download)" in res.said
    assert rig.stack.snapshot() == before
    json_run = rig.run("releases", "drop", "b", "--dry-run", "--json")
    assert json_run.doc["preview"]["title"] and json_run.doc["route"] == "dry-run"
    assert rig.stack.snapshot() == before
    assert pending.list_proposals(rig.ctx) == []


def test_an_unattended_drop_queues_a_pending_change_and_exits_3(rig):
    rig.held("a", "b")
    before = rig.stack.snapshot()
    res = rig.run("releases", "drop", "b")
    assert res.code == 3
    [proposal] = pending.list_proposals(rig.ctx)
    assert (proposal.kind, proposal.params) == ("release-drop", {"release": "b"})
    assert f"embeddington approve {proposal.id}" in res.said
    assert rig.stack.snapshot()[:5] == before[:5]  # the stores are untouched


def test_approve_on_the_queued_drop_runs_it(rig):
    rig.held("a", "b")
    rig.run("releases", "drop", "b")
    [proposal] = pending.list_proposals(rig.ctx)
    res = rig.run("approve", proposal.id, interactive=True, answer="y")
    assert res.code == 0, res.said
    assert set(rig.state().held) == {"a"}
    assert rig.points_of("b") == 0 and rig.points_of("a") > 0
    assert pending.get(rig.ctx, proposal.id).status == "applied"
    assert "removing its points" in res.said.lower()


def test_a_drop_that_fills_the_disk_while_journaling_is_the_disk_card(rig, monkeypatch):
    """Minor 2: EMB-91, "free space, then run it again", never EMB-99's "open an issue"."""
    import errno

    rig.held("a", "b")
    before = rig.stack.snapshot()

    def fills_the_disk(*_a, **_k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(drop_mod, "_journal_docs", fills_the_disk)
    res = rig.run("releases", "drop", "b", "--json", interactive=True, answer="y")

    assert res.code == 1
    card = res.doc["error"]
    assert card["code"] == "EMB-91" and "run the same command again" in card["fix"]
    assert list(drop_mod.backups_dir(rig.stack.state_dir).iterdir()) == []
    assert rig.stack.snapshot()[:5] == before[:5]
    assert set(rig.state().held) == {"a", "b"}


def test_drop_of_the_last_release_is_emb47(rig):
    rig.held("a")
    res = rig.run("releases", "drop", "a", "--json")
    assert res.code == 1
    assert (res.doc["kind"], res.doc["error"]["code"]) == ("release-change", "EMB-47")
    assert pending.list_proposals(rig.ctx) == []


def test_drop_of_a_release_not_held_is_emb46_not_already_done(rig):
    rig.held("a", "b")
    res = rig.run("releases", "drop", "zz", "--json")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-46"


def test_drop_on_a_single_release_install_is_emb49(rig):
    rig.legacy()
    res = rig.run("releases", "drop", "b", "--json")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-49"


def test_a_drop_that_finds_the_install_busy_is_emb94(rig, monkeypatch):
    rig.held("a", "b")

    def busy(*_a, **_k):
        raise rel_errors.InstallBusy()

    monkeypatch.setattr(drop_mod, "drop_release", busy)
    res = rig.run("releases", "drop", "b", "--json", interactive=True, answer="y")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-94"
    assert pending.list_proposals(rig.ctx, include_resolved=True)[0].status == "failed"


def test_a_drop_whose_publish_failed_is_emb93_and_its_command_republishes(rig, monkeypatch):
    """R70: the drop finished; the card's command republishes the search defaults."""
    rig.held("a", "b")
    real = state_mod.publish_search_defaults

    def full_disk(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(state_mod, "publish_search_defaults", full_disk)
    res = rig.run("releases", "drop", "b", "--json", interactive=True, answer="y")
    assert res.code == 1
    card = res.doc["error"]
    assert card["code"] == "EMB-93"
    assert "finished" in card["summary"] and "search defaults" in card["summary"]
    assert card["fix_command"] == "embeddington releases default current"
    assert set(rig.state().held) == {"a"}  # the drop itself finished
    assert state_mod.restoring_path(rig.stack.state_dir, "b").exists()  # stale drop marker
    offered = rig.stack.state_dir / "releases" / "offered.json"
    assert {o["name"]: o["held"] for o in json.loads(offered.read_text())}["b"] is True

    monkeypatch.setattr(state_mod, "publish_search_defaults", real)
    again = rig.run(*card["fix_command"].split()[1:], "--json")
    assert again.code == 0, again.doc
    assert {o["name"]: o["held"] for o in json.loads(offered.read_text())}["b"] is False
    assert (rig.stack.state_dir / "current_release").read_text() == "a\n"


def test_a_drop_of_a_release_no_longer_offered_names_every_kept_journal(rig):
    """8b minor: DropPreview.journal names only this drop's journal; name them all."""
    rig.held("a", "b")
    folder = drop_mod.backups_dir(rig.stack.state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    older = folder / "drop-b-2026-11-01T00-00-00+00-00.jsonl.zst"
    rig.stack.index = sized_index(drop=("b",))
    drop_mod.write_journal(
        "b", qdrant=rig.stack.qdrant, arango=rig.stack.arango, path=older, now=lambda: fx.NOW
    )
    res = rig.run("releases", "drop", "b", "--json", interactive=True, answer="y")
    assert res.code == 0, res.doc
    kept = sorted(p.name for p in folder.glob("drop-b-*.jsonl.zst"))
    assert len(kept) == 2
    for name in kept:
        assert name in res.doc["result"]


# --- default and pin ---


def test_default_sets_the_default_and_publishes(rig):
    rig.held("a", "b")
    res = rig.run("releases", "default", "b", "--json")
    assert res.code == 0
    assert (res.doc["kind"], res.doc["action"], res.doc["route"]) == (
        "release-change",
        "default",
        "apply",
    )
    assert rig.state().default_release == "b"
    assert (rig.stack.state_dir / "current_release").read_text() == "b\n"
    back = rig.run("releases", "default", "current")
    assert back.code == 0 and "a" in back.said
    assert rig.state().default_release == "current"
    assert (rig.stack.state_dir / "current_release").read_text() == "a\n"


def test_default_of_a_release_not_held_is_emb46(rig):
    rig.held("a")
    res = rig.run("releases", "default", "b", "--json")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-46"


def test_default_on_a_single_release_install_is_emb49(rig):
    rig.legacy()
    res = rig.run("releases", "default", "b", "--json")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-49"


@pytest.mark.parametrize("verb", ["default", "pin", "drop", "add"])
def test_a_name_that_is_not_a_release_name_is_emb46_never_the_feed_card(rig, verb):
    """R71: `releases default ../x` used to say the release feed couldn't be used."""
    rig.held("a", "b")
    res = rig.run("releases", verb, "../x", "--json")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-46"
    assert "feed" not in res.doc["error"]["summary"].lower()


def test_pin_and_unpin(rig):
    rig.held("a", "b")
    res = rig.run("releases", "pin", "a", "--json")
    assert res.code == 0 and res.doc["action"] == "pin"
    assert rig.state().held["a"].mode == "pinned"
    assert (rig.stack.state_dir / "releases" / "offered.json").exists()
    off = rig.run("releases", "pin", "a", "--off")
    assert off.code == 0 and "follows the current release" in off.said
    assert rig.state().held["a"].mode == "follow-current"


def test_pin_during_an_unfinished_migrate_is_emb96(rig):
    rig.held("a")
    current = rig.state()
    current.migrate_backup = "migrate-x"
    state_mod.save(rig.stack.state_dir, current)
    res = rig.run("releases", "pin", "a", "--json")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-96"


# --- migrate ---


def test_migrate_dry_run_changes_nothing(rig):
    rig.legacy()
    before = rig.stack.snapshot()
    res = rig.run("releases", "migrate", "--dry-run", "--json")
    assert res.code == 0
    assert res.doc["change"] == "release-migrate" and res.doc["route"] == "dry-run"
    assert res.doc["params"] == {"releases": "all"}
    assert "migrate-2026-12-05T12-00-00+00-00" in res.doc["preview"]["backup"]
    assert rig.stack.snapshot() == before
    assert rig.fakes.calls == []


def test_migrate_unattended_queues(rig):
    rig.legacy()
    res = rig.run("releases", "migrate", "--releases", "b")
    assert res.code == 3
    [proposal] = pending.list_proposals(rig.ctx)
    assert (proposal.kind, proposal.params) == ("release-migrate", {"releases": "b"})


def test_migrate_at_a_terminal_moves_the_install_and_prints_progress(rig):
    rig.legacy()
    res = rig.run("releases", "migrate", "--json", interactive=True, answer="y")
    assert res.code == 0, res.doc
    current = rig.state()
    assert set(current.held) == set(ALL) and current.migrated_at
    assert current.held["a"].mode == "follow-current" and current.held["b"].mode == "pinned"
    said = rig.ctx.console.file.getvalue().lower()
    assert "backing up" in said and "adding a" in said and "adding b" in said
    assert res.doc["warnings"] == []


def test_a_migrate_of_chosen_releases_that_stops_names_its_own_resume_command(rig):
    """Important 1: the card's command resumes with the same choice, never every release."""
    import urllib.error

    rig.legacy()
    real = rig.stack.recorder.download

    def offline(*a, **k):
        raise urllib.error.URLError("offline")

    rig.stack.recorder.download = offline
    res = rig.run("releases", "migrate", "--releases", "b", "--json", interactive=True, answer="y")
    assert res.code == 1
    card = res.doc["error"]
    assert card["code"] == "EMB-96"
    assert card["fix_command"] == "embeddington releases migrate --releases b"
    assert "embeddington releases migrate --releases b" in card["fix"]

    rig.stack.recorder.download = real
    again = rig.run(*card["fix_command"].split()[1:], "--json", interactive=True, answer="y")
    assert again.code == 0, again.doc
    assert set(rig.state().held) == {"b"}  # only what was chosen: a was never added


def test_a_migrate_with_index_warnings_is_a_success_with_warnings(rig):
    """R68/R72: every add's warning reaches the migrate's document; no card."""
    rig.legacy()
    _lexical_fails(rig.stack)
    res = rig.run("releases", "migrate", "--json", interactive=True, answer="y")
    assert res.code == 0, res.doc
    assert res.doc["status"] == "applied" and res.doc["warnings"]
    assert all("keyword search" in w for w in res.doc["warnings"])
    assert set(rig.state().held) == set(ALL)
    assert cards.recent_cards(rig.ctx.state_dir()) == []


def test_migrate_undo_passes_the_index_and_puts_the_install_back(rig, monkeypatch):
    rig.legacy()
    rig.run("releases", "migrate", interactive=True, answer="y")
    real, seen = migrate_mod.undo_migrate, []

    def spy(**kwargs):
        seen.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(migrate_mod, "undo_migrate", spy)
    res = rig.run("releases", "migrate", "--undo", "--json", interactive=True, answer="y")
    assert res.code == 0, res.doc
    assert res.doc["change"] == "release-migrate-undo"
    [call] = seen
    assert call["index"] is not None and call["index"].names() == list(ALL)
    assert rig.state() is None
    assert (rig.stack.state_dir / ".cursor").exists()


def test_migrate_undo_on_an_install_never_migrated_is_emb95(rig):
    rig.legacy()
    res = rig.run("releases", "migrate", "--undo", "--json")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-95"


def test_migrate_of_an_install_already_migrated_is_already_done(rig):
    rig.legacy()
    rig.run("releases", "migrate", interactive=True, answer="y")
    res = rig.run("releases", "migrate", "--json")
    assert res.code == 0 and res.doc["status"] == "already done"


def test_migrate_with_a_release_not_offered_is_emb46(rig):
    rig.legacy()
    res = rig.run("releases", "migrate", "--releases", "a,zz", "--json")
    assert res.code == 1 and res.doc["error"]["code"] == "EMB-46"


# --- the one-document rule (the test_json_purity pattern) ---

PURITY = [
    ("list", "a,b", ["releases", "list", "--json"], "releases", 0),
    ("bare", "a,b", ["releases", "--json"], "releases", 0),
    ("add-dry", "a", ["releases", "add", "b", "--dry-run", "--json"], "release-change", 0),
    ("add-queue", "a", ["releases", "add", "b", "--json"], "release-change", 3),
    ("drop-dry", "a,b", ["releases", "drop", "b", "--dry-run", "--json"], "release-change", 0),
    ("drop-queue", "a,b", ["releases", "drop", "b", "--json"], "release-change", 3),
    ("default", "a,b", ["releases", "default", "b", "--json"], "release-change", 0),
    ("pin", "a,b", ["releases", "pin", "a", "--json"], "release-change", 0),
    ("pin-off", "a,b", ["releases", "pin", "b", "--off", "--json"], "release-change", 0),
    ("migrate-dry", "legacy", ["releases", "migrate", "--dry-run", "--json"], "release-change", 0),
    ("migrate-queue", "legacy", ["releases", "migrate", "--json"], "release-change", 3),
    (
        "undo-dry",
        "migrated",
        ["releases", "migrate", "--undo", "--dry-run", "--json"],
        "release-change",
        0,
    ),
    ("undo-queue", "migrated", ["releases", "migrate", "--undo", "--json"], "release-change", 3),
]


def _arrange(rig, monkeypatch, shape):
    """Build the install ``shape`` names, then make every store call and state read chatter."""
    if shape in ("legacy", "migrated"):
        rig.legacy()
        if shape == "migrated":
            assert rig.run("releases", "migrate", interactive=True, answer="y").code == 0
    else:
        rig.held(*shape.split(","))
    rig.noisy = True
    real = state_mod.load

    def load(state_dir):
        print("noise from load")
        return real(state_dir)

    monkeypatch.setattr(state_mod, "load", load)


@pytest.mark.parametrize("case", PURITY, ids=[c[0] for c in PURITY])
def test_every_releases_json_run_prints_exactly_one_document(rig, monkeypatch, case):
    _id, shape, argv, kind, code = case
    _arrange(rig, monkeypatch, shape)
    res = rig.run(*argv)
    assert res.code == code
    assert (res.doc["schema"], res.doc["kind"]) == (1, kind)
    assert "noise from" in res.err  # the chatter went to stderr, not into the document


def test_an_applied_change_under_json_is_one_document_too(rig, monkeypatch):
    _arrange(rig, monkeypatch, "a")
    res = rig.run("releases", "add", "b", "--json", interactive=True, answer="y")
    assert res.code == 0 and res.doc["status"] == "applied"
    assert "noise from" in res.err


@pytest.mark.parametrize("case", PURITY, ids=[c[0] for c in PURITY])
def test_a_card_from_the_wiring_is_still_one_document(rig, monkeypatch, case):
    _id, shape, argv, kind, _code = case
    _arrange(rig, monkeypatch, shape)

    def no_password(_ctx):
        raise SetupError("EMB-33", f"no password {fx.CANARY}", "re-run the installer")

    monkeypatch.setattr(release_changes, "connect", no_password)
    res = rig.run(*argv)
    assert res.code == 1
    assert (res.doc["schema"], res.doc["kind"], res.doc["error"]["code"]) == (1, kind, "EMB-33")


@pytest.mark.parametrize("case", PURITY, ids=[c[0] for c in PURITY])
def test_an_unexpected_exception_is_one_emb99_document(rig, monkeypatch, case):
    _id, shape, argv, kind, _code = case
    _arrange(rig, monkeypatch, shape)

    def kaboom(_ctx):
        raise RuntimeError(f"kaboom {fx.CANARY}")

    monkeypatch.setattr(release_changes, "connect", kaboom)
    res = rig.run(*argv)
    assert res.code == 1
    assert (res.doc["kind"], res.doc["error"]["code"]) == (kind, "EMB-99")
    assert "RuntimeError" in res.doc["error"]["summary"]
    assert fx.CANARY not in res.out


@pytest.mark.parametrize(
    "argv",
    [
        ["releases", "list"],
        ["releases", "add", "b", "--dry-run"],
        ["releases", "drop", "b"],
        ["releases", "default", "b"],
        ["releases", "pin", "a"],
    ],
)
def test_human_runs_write_nothing_to_stdout_but_the_console(rig, argv):
    rig.held("a", "b")
    res = rig.run(*argv)
    assert res.out == "" and res.said


# --- NB1: a drop of a release an interrupted install still has to add (R84) ---


def _still_to_add(rig, *names):
    from installer import pending_adds

    pending_adds.write(rig.stack.state_dir, list(names))


def _recorded(rig):
    from installer import pending_adds

    return pending_adds.read(rig.stack.state_dir)


@pytest.mark.parametrize("held", [("a",), ()], ids=["some-held", "none-held"])
def test_a_person_at_a_terminal_takes_a_release_still_to_add_off_at_once(rig, held):
    """R84: the person's own install-time choice, undone at once, as before."""
    rig.held(*held)
    _still_to_add(rig, "b")

    res = rig.run("releases", "drop", "b", "--json", interactive=True)

    assert res.code == 0 and res.doc["route"] == "pending-cleared"
    assert res.doc["status"] == "applied" and res.doc["change"] == "release-cancel-add"
    assert _recorded(rig) == []
    assert "b won't be added" in res.said
    assert pending.list_proposals(rig.ctx) == []


@pytest.mark.parametrize(
    ("interactive", "flags", "env"),
    [
        (False, (), None),
        (True, (), {"CLAUDECODE": "1"}),
        (True, ("--yes",), None),
    ],
    ids=["no-terminal", "inside-claude-code", "yes"],
)
def test_with_no_person_present_a_drop_of_a_release_still_to_add_waits_in_pending(
    rig, interactive, flags, env
):
    """NB1: Claude (or an unattended run) can't cancel a person's choice; it waits for them."""
    rig.held("a")
    _still_to_add(rig, "b")

    res = rig.run("releases", "drop", "b", *flags, "--json", interactive=interactive, env=env)

    assert res.code == 3 and res.doc["route"] == "queue" and res.doc["status"] == "pending"
    assert _recorded(rig) == ["b"]
    [proposal] = pending.list_proposals(rig.ctx)
    assert (proposal.kind, proposal.params) == ("release-cancel-add", {"release": "b"})
    assert res.doc["proposal_id"] == proposal.id

    approved = rig.run("approve", proposal.id, interactive=True, answer="y")
    assert approved.code == 0, approved.said
    assert _recorded(rig) == []
    assert pending.get(rig.ctx, proposal.id).status == "applied"


def test_a_dry_run_drop_of_a_release_still_to_add_previews_and_changes_nothing(rig):
    rig.held("a")
    _still_to_add(rig, "b")

    res = rig.run("releases", "drop", "b", "--dry-run", "--json", interactive=True)

    assert res.code == 0 and res.doc["route"] == "dry-run" and res.doc["status"] == "previewed"
    assert res.doc["change"] == "release-cancel-add" and res.doc["preview"]
    assert _recorded(rig) == ["b"]
    assert pending.list_proposals(rig.ctx) == []


@pytest.mark.parametrize("flags", [(), ("--dry-run",)], ids=["drop", "dry-run"])
def test_a_drop_of_a_release_still_to_add_that_an_add_left_part_of_says_what_will_happen(
    rig, flags
):
    """NB1: the next run finishes a half-added release first, whatever the record says, so
    the record keeps it and the card says so (never "won't be added")."""
    rig.held("a")
    _still_to_add(rig, "b", "c")
    state_mod.restoring_path(rig.stack.state_dir, "b").write_text("{}\n")  # an add's marker

    res = rig.run("releases", "drop", "b", *flags, "--json", interactive=True)

    assert res.code == 1
    card = res.doc["error"]
    text = " ".join(f"{card['summary']} {card['fix']}".split())
    assert "the next run finishes it" in text
    assert "nothing else can be added beside its data" in text
    assert "embeddington releases drop b" in text
    assert "won't be added" not in res.said
    assert _recorded(rig) == ["b", "c"]


def test_a_drop_of_a_release_still_to_add_waits_for_a_busy_install(rig):
    """NB1: the record is rewritten under the install lock, so a running install can't put
    the name back; a busy install refuses with EMB-94 and the record is unchanged."""
    rig.held("a")
    _still_to_add(rig, "b")

    with fx.lock_held_by_another_process(rig.stack.state_dir) as child:
        res = rig.run("releases", "drop", "b", "--json", interactive=True)
        child.stdin.close()
        assert child.wait(timeout=10) == 0

    assert res.code == 1 and res.doc["error"]["code"] == "EMB-94"
    assert _recorded(rig) == ["b"]


def test_list_reads_the_kept_backups_where_drop_keeps_them(rig, monkeypatch):
    """R90: one source of truth for the backups folder."""
    elsewhere = rig.root / "elsewhere"
    monkeypatch.setattr(drop_mod, "backups_dir", lambda _state_dir: elsewhere)
    rig.held("a")

    res = rig.run("releases", "list", "--json")

    assert res.doc["backups"] == str(elsewhere)
