"""Every state a held release can be in, and what each place says and does about it (#266).

A table of states is run through the production steps (`cli._production_deps`) with the real
store writers on fake clients: the check, the status (Home shows its ``fix`` lines), the release
list, the proof of life, a Repair and the nightly update. Three things hold in all of them: a
release that isn't whole is named with a fix that works, no place calls such an install healthy,
and nothing advises ``--force-baseline``, which an install that holds releases refuses.
"""

import copy
import dataclasses
import io
import itertools
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from qdrant_client.http.exceptions import UnexpectedResponse
from rich.console import Console

from consumer import writers
from consumer.releases import add as add_mod
from consumer.releases import drop as drop_mod
from consumer.releases import state as state_mod
from consumer.releases import stores
from consumer.releases.lock import install_lock
from installer import cli, import_step, release_import, status
from installer.engine import cards, levels, release_cards
from installer.errors import SetupError, repair_helps
from installer.runner import RunResult
from tests.installer.conftest import FakeRun
from tests.installer.engine.test_apply import (  # noqa: F401 - box is a fixture
    apply,
    box,
    make_existing,
)
from tests.installer.engine.test_release_changes import sized_index, sized_stack
from tests.installer.engine.test_release_verbs import Rig
from tests.installer.test_cli import ALL_GOOD
from tests.installer.test_release_wizard import real_import
from tests.releases import fixtures as fx
from tests.releases.test_update import _c_feed, _deletes_in_a, _with_diffs

STATES = ("whole", "gone", "add", "add, nothing there", "drop", "drop, nothing there")
FEWER = ("whole", "gone", "add", "drop")
COMMAND = re.compile(r"embeddington (?:releases (add|drop) (NAME|[a-z]+)|(update))\b")


def _index(offered):
    """An index whose current release is c, so that a and b can both be taken off it."""
    index = sized_index()
    c = dataclasses.replace(index.get("a"), name="c", label="Gamma", feed_tag="feed-c")
    kept = [dataclasses.replace(e, status="updated") for e in index.releases if e.name in offered]
    return dataclasses.replace(index, current="c", releases=(c, *kept))


class Machine:
    """An install on fakes, everything production but the stores, the feed and the containers."""

    def __init__(self, b, rig, stack, monkeypatch):
        self.b, self.rig, self.stack, self.monkeypatch = b, rig, stack, monkeypatch
        self.held = sorted(state_mod.load(stack.state_dir).held)
        self.good = {name: self.count(name) for name in self.held}
        self.asked = []
        real = stack.fetcher

        def fetcher():
            self.asked.append(real())
            return self.asked[-1]

        monkeypatch.setattr(stack, "fetcher", fetcher)

    def count(self, name):
        return stores.count_release(self.stack.qdrant, self.stack.arango, name)

    def marker(self, name):
        return state_mod.restoring_path(self.stack.state_dir, name)

    def put(self, name, how):
        points = self.stack.qclient.points
        mine = sorted(k for k, p in points.items() if p["payload"]["release"] == name)
        for key in {"whole": [], "add": mine[:1], "drop": mine[:1]}.get(how, mine):
            del points[key]
        if how.startswith("add"):
            self.marker(name).write_text("{}\n")
        elif how.startswith("drop"):
            self.marker(name).write_text('{"op": "drop"}\n')

    def offer(self, *names):
        self.stack.index = _index(names)
        current = state_mod.load(self.stack.state_dir)
        state_mod.publish_search_defaults(self.stack.state_dir, current, self.stack.index)

    def broken(self):
        """The held releases that aren't whole now."""
        held = state_mod.load(self.stack.state_dir).held
        return {
            name
            for name in held
            if self.marker(name).exists()
            or self.count(name) != self.good.get(name, self.count(name))
        }

    def downloads(self):
        """The big files asked for since the last look."""
        urls = [u for one in self.asked for u in one.requested if u.endswith(".zst")]
        self.asked.clear()
        return urls

    def baselines(self):
        """The baseline files among `downloads`; one baseline is two of them."""
        return [u for u in self.downloads() if ".qdrant." in u or ".arango." in u]

    # --- the places ---

    def check(self):
        _results, rows, healthy = cli._doctor_rows(self.b.deps)
        return healthy, {name: detail for name, _ok, detail, *_ in map(tuple, rows)}

    def status(self):
        root = self.b.ctx.home
        return status.collect_status(
            self.b.deps,
            run=FakeRun([RunResult(0, "v1.2.3\n", "")]),
            repo_root=self.b.ctx.repo_root,
            env={"PATH": "", "EMBEDDINGTON_HOME": str(self.stack.state_dir)},
            home=root,
            platform="linux",
        )

    def shown(self, doc):
        out = io.StringIO()
        status.render_status(Console(file=out, width=400), doc)
        return out.getvalue()

    def listed(self):
        res = self.rig.run("releases", "list")
        assert res.code == 0
        return " ".join(res.said.split())

    def proof(self):
        """The card of the proof of life, or None when it passes."""
        try:
            self.b.deps["proof_of_life"](None)
        except SetupError as err:
            return cards.card(err)
        return None

    def places(self):
        """{place: what it says}, of all of them."""
        doc = self.status()
        return {
            "check": json.dumps(self.check()[1], ensure_ascii=False),
            "status": "\n".join(doc["fix"]),
            "shown": self.shown(doc),
            "list": self.listed(),
            "proof": json.dumps(self.proof()),
        }

    # --- the runs ---

    def repair(self):
        return apply(self.b, "mode=repair")

    def main(self, *argv, person):
        with self.monkeypatch.context() as patch:
            for name in ("CLAUDECODE", "EMBEDDINGTON_ACTOR"):
                patch.delenv(name, raising=False)
            patch.setattr(levels, "is_interactive", lambda *_a: person)
            patch.setattr(cli.time, "sleep", lambda _s: None)
            out = Console(file=io.StringIO(), width=400)
            code = cli.main(list(argv), console=out, deps=self.b.deps, input_fn=lambda: "")
        return code, out.file.getvalue()

    def nightly(self):
        return self.main("--yes", person=False)

    def follow(self, text, pick):
        """Do what the first line of ``text`` with a command says.

        ``pick`` chooses among commands that are given as a choice; of steps, the first one goes
        first, and the next look says what is left.
        """
        line = next(line for line in text.splitlines() if COMMAND.search(line))
        pick = 0 if "first" in line else pick
        verb, name, update = list(COMMAND.finditer(line))[pick].groups()
        if update:
            code, said = self.main("--update", "--yes", person=True)
            return
        name = "c" if name == "NAME" else name
        res = self.rig.run("releases", verb, name, interactive=True, answer="y")
        assert res.code == 0, (line, res.said)


@pytest.fixture
def install(box, ctx_factory, monkeypatch, capfd, tmp_path):  # noqa: F811
    """``install("a", "b")``: a `Machine` that holds those releases, whole."""

    def make(*held):
        b = box(state=ALL_GOOD)
        on_path = {**b.ctx.env, "PATH": str(b.ctx.home / ".local" / "bin")}
        b.ctx = dataclasses.replace(b.ctx, env=on_path)  # else a PATH change waits after each run
        make_existing(b)
        (b.ctx.repo_root / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={fx.CANARY}\n")
        rig = Rig(ctx_factory, monkeypatch, capfd, tmp_path)
        stack = rig.stack = sized_stack(tmp_path)
        for name in held:
            stack.add(name, mode="pinned")
        stack.set_feed(_c_feed(tmp_path))
        for cls, writer in (
            (writers.QdrantConsumerWriter, stack.qdrant),
            (writers.ArangoConsumerWriter, stack.arango),
        ):
            monkeypatch.setattr(cls, "connect", classmethod(lambda _c, *_a, _w=writer, **_k: _w))

        def run(cmd, **_how):
            listing = list(cmd)[:3] == ["docker", "compose", "ps"]
            return RunResult(0, "qdrant\narango\nembed\n" if listing else "", "")

        real = cli._production_deps(b.ctx.repo_root, SimpleNamespace(), run)
        b.deps.update({name: real[name] for name in ("detect_state", "proof_of_life")})
        b.deps["run_import"] = real_import(stack, tmp_path)
        machine = Machine(b, rig, stack, monkeypatch)
        machine.offer("a", "b")
        return machine

    return make


def _one():
    return [(("a", how, offered),) for how in STATES for offered in (True, False)]


def _two():
    each = list(itertools.product(FEWER, (True, False)))
    return [
        (("a", *first), ("b", *second))
        for first, second in itertools.combinations_with_replacement(each, 2)
    ]


def _name(case):
    return " + ".join(f"{how}{'' if offered else ' (not offered)'}" for _n, how, offered in case)


def _set_up(install, case):
    machine = install(*(name for name, _how, _offered in case))
    for name, how, _offered in case:
        machine.put(name, how)
    machine.offer(*(name for name, _how, offered in case if offered))
    return machine


def _expect_told(machine, broken):
    """Each place names each release in ``broken`` and no other, and none calls it healthy."""
    healthy, _rows = machine.check()
    assert healthy is (not broken)
    places = machine.places()
    for place, said in places.items():
        assert "force-baseline" not in said, place
        for name in machine.held:
            told = re.search(rf"data of [a-z, ]*\b{name}\b|\b{name} is incomplete", said)
            if place == "list":  # one line for each release, whole ones too
                told = re.search(rf"\b{name} pinned (?:(?! pinned ).)*?(is gone|incomplete)", said)
            assert bool(told) is (name in broken), (place, name, said)
    doc = machine.status()["releases"]
    assert {*doc["emptied"], *doc["incomplete"]} == broken
    assert bool(doc["advice"]) is bool(broken)
    return places


@pytest.mark.parametrize("case", [*_one(), *_two()], ids=_name)
def test_every_place_names_what_isnt_whole_and_a_repair_ends_well_or_says_what_else_to_do(
    install, case
):
    machine = _set_up(install, case)
    _expect_told(machine, {name for name, how, _offered in case if how != "whole"})

    code, said = machine.nightly()
    assert machine.downloads() == [] and "force-baseline" not in said
    assert code == (1 if machine.broken() else 0)

    left = {
        name
        for name, how, offered in case
        if how.startswith("drop") or (how != "whole" and not offered)
    }
    for _again in range(2):
        doc = machine.repair()
        assert machine.broken() == left
        assert doc["exit_code"] == (1 if left else 0)
        assert "force-baseline" not in json.dumps(doc)
        assert len(doc["errors"]) == len(left)
        for card, name in zip(doc["errors"], sorted(left), strict=True):
            assert card["code"] == "EMB-44" and name in card["summary"]
            assert "Repair" not in card["fix"] and "embeddington update" not in card["fix"]
            assert not repair_helps(card["code"], "repair", card["repair"])
        _expect_told(machine, left)
    assert machine.nightly()[0] == (1 if left else 0)


@pytest.mark.parametrize("pick", [0, -1], ids=["first", "last"])
@pytest.mark.parametrize("place", ["status", "proof"])
@pytest.mark.parametrize("case", [*_one(), *_two()], ids=_name)
def test_the_advice_works_when_it_is_followed(install, case, place, pick):
    """Until the place says nothing more; a card can name more than one command."""
    machine = _set_up(install, case)
    for _step in range(6):
        if not machine.broken():
            break
        machine.follow(machine.places()[place], pick)
    assert machine.broken() == set()
    assert state_mod.load(machine.stack.state_dir).held
    _expect_told(machine, set())


def test_an_index_that_dropped_the_release_since_the_last_update_is_learned_by_a_repair(install):
    """Until then nobody here knows it, so the first advice is to repair it, once."""
    machine = install("a", "b")
    machine.put("b", "gone")
    machine.stack.index = _index(("a",))  # nothing published it here yet
    assert "embeddington update" in machine.places()["status"]
    [card] = machine.repair()["errors"]
    assert "no longer offers" in card["summary"]
    assert "embeddington releases drop b" in machine.places()["status"]


# --- a fill that stops part way ------------------------------------------------------------


class Killed(BaseException):
    """The process ended here: nothing after this line ran."""


def _stop_at(machine, step, kill):
    """Make the next fill stop at ``step``, by an error or (``kill``) by the end of the process.

    A kill also skips every clean-up, so the marker that was there then is there afterwards.
    Returns a callable that puts things back as a kill leaves them.
    """
    stack, patch, left = machine.stack, machine.monkeypatch, {}

    def stop(*_a, **_k):
        if left:
            return False
        for name in machine.held:
            marker = machine.marker(name)
            if marker.exists():
                left[marker] = marker.read_text()
        left[None] = None
        raise Killed if kill else OSError(28, "No space left on device")

    def before(owner, name):
        real = getattr(owner, name)

        def wrapped(*args, **kwargs):
            stop()
            return real(*args, **kwargs)

        patch.setattr(owner, name, wrapped)

    if step == "download":
        before(stack.recorder, "download")
    elif step == "staging":
        before(stack.recorder, "restore_arango_dump")
    elif step == "first live write":
        before(stack.recorder, "ensure_named_graph")
    elif step == "half the points":
        patch.setattr(add_mod, "QDRANT_BATCH", 1)
        real = stack.qclient.upsert

        def upsert(*args, **kwargs):
            if stack.qclient.upsert_batches and len(stack.qclient.upsert_batches[-1]) == 1:
                stop()
            return real(*args, **kwargs)

        patch.setattr(stack.qclient, "upsert", upsert)
        stack.qclient.upsert_batches.clear()
    elif step == "before the state is saved":
        before(state_mod, "save")
    elif step == "a diff":
        before(add_mod, "apply_chain")

    def after():
        for marker, text in left.items():
            if kill and marker is not None:
                marker.write_text(text)
        assert left, "the fill never came to this step"

    return after


STEPS = (
    "download",
    "staging",
    "first live write",
    "half the points",
    "before the state is saved",
    "a diff",
)


@pytest.mark.parametrize("night_first", [True, False], ids=["nightly first", "repair first"])
@pytest.mark.parametrize("held", [("a",), ("a", "b")], ids=["one held", "two held"])
@pytest.mark.parametrize("kill", [False, True], ids=["error", "kill"])
@pytest.mark.parametrize("step", STEPS)
def test_a_fill_that_stopped_anywhere_is_finished_by_the_next_repair(
    install, tmp_path, step, kill, held, night_first
):
    machine = install(*held)
    if step == "a diff":
        _with_diffs(machine.stack, tmp_path, "a", _deletes_in_a())
        assert machine.nightly()[0] == 0
        machine.good["a"] = machine.count("a")
    machine.put("a", "gone")
    after = _stop_at(machine, step, kill)
    if kill:
        with pytest.raises(Killed):
            machine.repair()
        after()
    else:
        doc = machine.repair()
        after()
        assert doc["exit_code"] == 1 and "force-baseline" not in json.dumps(doc)
        [card] = doc["errors"]
        assert card["code"] == "EMB-91" and re.search(r"\ba\b", card["summary"])

    whole = step == "a diff"  # the baseline is in; the diff follows
    if not whole:
        _expect_told(machine, {"a"})
    machine.downloads()
    if night_first:
        code, said = machine.nightly()
        assert code == (0 if whole else 1) and "force-baseline" not in said
        assert not machine.baselines()
    doc = machine.repair()
    assert (doc["exit_code"], doc["errors"]) == (0, [])
    assert machine.broken() == set()
    _expect_told(machine, set())
    assert machine.nightly()[0] == 0


# --- a person's drop that stops part way -----------------------------------------------------


def _stop_drop_at(machine, step, kill):
    """Make the next drop stop at ``step``, by an error or by the end of the process.

    A drop puts the stores back after an error. A killed one can't, so its rollback ends too.
    """
    stack, patch, stopped = machine.stack, machine.monkeypatch, []

    def stop():
        if not stopped:
            stopped.append(step)
            raise Killed if kill else OSError(5, "Input/output error")

    def before(owner, name, *, only=lambda *_a: True):
        real = getattr(owner, name)

        def wrapped(*args, **kwargs):
            if only(*args):
                stop()
            return real(*args, **kwargs)

        patch.setattr(owner, name, wrapped)

    owner, name = {
        "journal": (drop_mod, "write_journal"),
        "marker": (state_mod.os, "replace"),
        "points": (stack.qdrant, "delete_points_in_release"),
        "edges": (stack.arango, "put_edges"),
        "entities": (stack.arango, "put_entities"),
        "checks": (drop_mod, "_removal_problems"),
        "rollback": (drop_mod, "_removal_problems"),
        "state": (state_mod, "save"),
        "defaults": (state_mod, "publish_search_defaults"),
    }[step]
    before(owner, name, only=lambda *a: step != "marker" or str(a[-1]).endswith(".restoring"))

    def killed(*_args):
        raise Killed

    if kill or step == "rollback":
        patch.setattr(drop_mod, "_roll_back", killed)
    return stopped


NOT_YET = ("journal", "marker")  # nothing of the release is changed before these are done
REMOVING = ("points", "edges", "entities", "checks", "rollback", "state")


def _drop_that_stops(machine, step, kill):
    """Drop a as a person does, stopped at ``step``; the patches are gone afterwards."""
    with pytest.MonkeyPatch.context() as patch:
        kept, machine.monkeypatch = machine.monkeypatch, patch
        stopped = _stop_drop_at(machine, step, kill)
        try:
            if kill or step == "rollback":
                with pytest.raises(Killed):
                    machine.rig.run("releases", "drop", "a", interactive=True, answer="y")
            else:
                res = machine.rig.run("releases", "drop", "a", interactive=True, answer="y")
                assert res.code == 1
        finally:
            machine.monkeypatch = kept
    assert stopped, "the drop never came to this step"


def _op(machine):
    return state_mod.restoring_op(machine.stack.state_dir, "a")


@pytest.mark.parametrize("pick", [0, -1], ids=["first", "last"])
@pytest.mark.parametrize("kill", [False, True], ids=["error", "kill"])
@pytest.mark.parametrize("step", REMOVING)
@pytest.mark.parametrize("how", ["add", "add, nothing there"])
def test_a_stopped_drop_of_an_incomplete_release_isnt_added_again_unasked(
    install, how, step, kill, pick
):
    """The last thing a person asked for was to have it gone."""
    machine = install("a", "b")
    machine.put("a", how)
    _drop_that_stops(machine, step, kill)

    assert _op(machine) == "drop"
    _expect_told(machine, {"a"})
    machine.downloads()
    assert machine.nightly()[0] == 1
    for _again in range(2):
        doc = machine.repair()
        assert doc["exit_code"] == 1 and [c["repair"] for c in doc["errors"]] == [False]
        assert machine.downloads() == [] and _op(machine) == "drop"
    machine.follow(machine.places()["status"], pick)
    assert machine.broken() == set() and _op(machine) is None
    assert ("a" in state_mod.load(machine.stack.state_dir).held) is (pick == -1)


@pytest.mark.parametrize("kill", [False, True], ids=["error", "kill"])
@pytest.mark.parametrize("step", NOT_YET)
def test_a_drop_that_stops_before_it_changes_anything_leaves_the_adds_marker(install, step, kill):
    machine = install("a", "b")
    machine.put("a", "add")
    before = machine.marker("a").read_text()
    _drop_that_stops(machine, step, kill)
    assert machine.marker("a").read_text() == before
    assert machine.repair()["exit_code"] == 0 and machine.broken() == set()


def test_a_refused_drop_leaves_the_adds_marker(install):
    machine = install("a")
    machine.put("a", "add")
    before = machine.marker("a").read_text()
    assert machine.rig.run("releases", "drop", "a", interactive=True, answer="y").code == 1
    assert machine.marker("a").read_text() == before


@pytest.mark.parametrize("kill", [False, True], ids=["error", "kill"])
def test_a_drop_that_stops_after_the_state_is_saved_is_done(install, kill):
    """Nothing of it is left and it isn't held: no place asks to add it again."""
    machine = install("a", "b")
    machine.put("a", "add")
    _drop_that_stops(machine, "defaults", kill)
    assert "a" not in state_mod.load(machine.stack.state_dir).held and _op(machine) != "add"
    assert machine.count("a") == stores.ReleaseCounts(0, 0, 0)
    assert "partial data" not in machine.listed()
    machine.downloads()
    assert machine.repair()["exit_code"] == 0 and machine.downloads() == []


@pytest.mark.parametrize("kill", [False, True], ids=["error", "kill"])
@pytest.mark.parametrize("step", REMOVING)
def test_a_stopped_drop_of_a_whole_release_is_a_question_or_undone(install, step, kill):
    machine = install("a", "b")
    _drop_that_stops(machine, step, kill)
    undone = not kill and step != "rollback"
    assert _op(machine) == (None if undone else "drop")
    assert machine.broken() == (set() if undone else {"a"})


@pytest.mark.parametrize("first", ["add", "drop"])
def test_a_marker_is_replaced_whole_and_never_written_over(install, tmp_path, first):
    """A second name for the old file shows whether anything wrote into it."""
    machine = install("a", "b")
    machine.put("a", first)
    marker, old = machine.marker("a"), tmp_path / "old-marker"
    before = marker.read_text()
    os.link(marker, old)
    replace, swaps = os.replace, []

    def watched(new, path):
        if str(path) == str(marker):
            swaps.append((marker.read_text(), json.loads(Path(new).read_text()).get("op", "add")))
        return replace(new, path)

    machine.monkeypatch.setattr(state_mod.os, "replace", watched)
    if first == "add":
        _drop_that_stops(machine, "points", True)
    else:
        _add_that_stops(machine, "download", True)
    assert swaps == [(before, "drop" if first == "add" else "add")]
    assert old.read_text() == before


# --- and the reverse: an add asked for after a drop that stopped --------------------------------


def _add_that_stops(machine, step, kill):
    with pytest.MonkeyPatch.context() as patch:
        kept, machine.monkeypatch = machine.monkeypatch, patch
        after = _stop_at(machine, step, kill)
        try:
            if kill:
                with pytest.raises(Killed):
                    machine.rig.run("releases", "add", "a", interactive=True, answer="y")
            else:
                res = machine.rig.run("releases", "add", "a", interactive=True, answer="y")
                assert res.code == 1
        finally:
            machine.monkeypatch = kept
    after()


@pytest.mark.parametrize("kill", [False, True], ids=["error", "kill"])
@pytest.mark.parametrize("step", [s for s in STEPS if s != "a diff"])
def test_an_add_that_stops_after_a_stopped_drop_reads_as_a_stopped_add(install, step, kill):
    machine = install("a", "b")
    machine.put("a", "drop")
    _add_that_stops(machine, step, kill)
    assert _op(machine) == "add"
    _expect_told(machine, {"a"})
    machine.downloads()
    assert machine.nightly()[0] == 1 and machine.downloads() == []
    assert machine.repair()["exit_code"] == 0 and machine.broken() == set()


def test_an_add_that_is_refused_leaves_the_drops_marker(install):
    machine = install("a", "b")
    machine.put("a", "drop")
    machine.stack.recorder.free = 1
    assert machine.rig.run("releases", "add", "a", interactive=True, answer="y").code == 1
    assert _op(machine) == "drop"


# --- a store that isn't ready yet at the import ---------------------------------------------------


def _not_ready(machine, which, times):
    """The import's first ``times`` questions to one store fail, as while it starts."""
    writer, name = {
        "qdrant": (machine.stack.qdrant, "has_points_in_release"),
        "arango": (machine.stack.arango, "has_entities_tagged"),
    }[which]
    real, asked, imports = getattr(writer, name), [], []
    run_import = machine.b.deps["run_import"]

    def importing(*args, **kwargs):
        imports.append(1)
        return run_import(*args, **kwargs)

    machine.b.deps["run_import"] = importing

    def ask(release):
        asked.extend([release] * bool(imports))
        if imports and len(asked) <= times:
            if which == "arango":
                machine.stack.live.server_error = (503, "service unavailable", 503)
                try:
                    return real(release)
                finally:
                    machine.stack.live.server_error = None
            raise UnexpectedResponse(503, "Service Unavailable", b"starting", None)
        return real(release)

    machine.monkeypatch.setattr(writer, name, ask)


def _update(machine):
    """An update that a person starts: (exit code, how often it waited, the cards it kept)."""
    waits = []
    with machine.monkeypatch.context() as patch:
        for name in ("CLAUDECODE", "EMBEDDINGTON_ACTOR"):
            patch.delenv(name, raising=False)
        patch.setattr(levels, "is_interactive", lambda *_a: True)
        patch.setattr(cli.time, "sleep", waits.append)
        out = Console(file=io.StringIO(), width=400)
        argv = ["--update", "--yes"]
        code = cli.main(argv, console=out, deps=machine.b.deps, input_fn=lambda: "")
    return code, waits, cards.recent_cards(machine.stack.state_dir)


@pytest.mark.parametrize("which", ["qdrant", "arango"])
@pytest.mark.parametrize("how", ["add", "gone", "behind"])
def test_a_store_that_isnt_ready_once_gets_the_second_try(install, tmp_path, which, how):
    machine = install("a")
    if how == "behind":
        _with_diffs(machine.stack, tmp_path, "a", _deletes_in_a())
    else:
        machine.put("a", how)
    _not_ready(machine, which, 1)
    code, waits, kept = _update(machine)
    assert (code, waits, kept) == (0, [5], [])
    if how == "behind":
        assert state_mod.load(machine.stack.state_dir).held["a"].cursor == "a-d1"
    else:
        assert machine.broken() == set()
        assert len(machine.baselines()) == 2


@pytest.mark.parametrize("which", ["qdrant", "arango"])
@pytest.mark.parametrize("how", ["add", "behind"])
def test_a_store_that_stays_unready_has_the_stores_card(install, tmp_path, which, how):
    machine = install("a")
    if how == "behind":
        _with_diffs(machine.stack, tmp_path, "a", _deletes_in_a())
    else:
        machine.put("a", how)
    _not_ready(machine, which, 10**6)
    code, waits, kept = _update(machine)
    assert (code, waits) == (1, [5]) and machine.downloads() == []
    assert kept and {card["code"] for card in kept} == {"EMB-44"}
    for card in kept:
        assert "queried" in card["summary"] or "could not query" in card["summary"]
        assert "503" in card["summary"] and "issues" not in card["fix"]
        assert repair_helps(card["code"], card["flow"], card["repair"])
    last = state_mod.load(machine.stack.state_dir).held["a"].last_update
    assert last["outcome"] == "failed" and "repeats" not in last  # one run, not two in a row
    assert "in a row" not in "\n".join(machine.status()["fix"])


@pytest.mark.parametrize("which", ["qdrant", "arango"])
def test_a_store_that_is_down_for_two_updates_counts_two_and_not_four(install, tmp_path, which):
    """Each of them tries twice; `repeated_failures` counts the updates."""
    machine = install("a")
    _with_diffs(machine.stack, tmp_path, "a", _deletes_in_a())
    _not_ready(machine, which, 10**6)
    counts = []
    for _run in range(3):
        assert _update(machine)[:2] == (1, [5])
        last = state_mod.load(machine.stack.state_dir).held["a"].last_update
        counts.append(last.get("repeats", 1))
    assert counts == [1, 2, 3]


def test_no_second_try_when_it_would_download_another_release_again(install):
    """a's store isn't ready for one question, and b's download fills the disk."""
    machine = install("a", "b")
    for name in ("a", "b"):
        machine.put(name, "add")
    _not_ready(machine, "arango", 1)
    after = _stop_at(machine, "first live write", False)
    code, waits, kept = _update(machine)
    after()
    assert (code, waits) == (1, [])
    assert sorted(card["code"] for card in kept) == ["EMB-44", "EMB-91"]
    assert len(machine.baselines()) == 2


def test_a_fill_that_a_full_disk_stops_isnt_downloaded_a_second_time(install):
    machine = install("a", "b")
    machine.put("a", "add")
    after = _stop_at(machine, "first live write", False)
    code, waits, kept = _update(machine)
    after()
    assert (code, waits) == (1, []) and [card["code"] for card in kept] == ["EMB-91"]
    assert len(machine.baselines()) == 2


def test_a_store_that_cant_answer_on_a_full_disk_keeps_the_disks_card(install, monkeypatch):
    machine = install("a")
    machine.put("a", "add")
    _not_ready(machine, "arango", 10**6)
    usage = SimpleNamespace(total=10**12, used=10**12, free=10**6)
    monkeypatch.setattr(release_cards.shutil, "disk_usage", lambda _p: usage)
    code, _waits, kept = _update(machine)
    assert code == 1 and [card["code"] for card in kept] == ["EMB-91"]
    assert machine.downloads() == []


# --- a migrate or an undo that didn't finish, and a change that is running ----------------------


@pytest.mark.parametrize("what", ["migrate", "undo"])
@pytest.mark.parametrize("how", ["gone", "add", "whole"])
def test_an_unfinished_migrate_or_undo_is_named_with_its_own_command(install, what, how):
    """Any other change is refused until it is finished, so a refill is no advice."""
    machine = install("a", "b")
    for name in ("a", "b"):
        machine.put(name, how)
    current = state_mod.load(machine.stack.state_dir)
    current.migrate_backup = "migrate-x"
    if what == "undo":
        current.migrated_at = current.undo_started = fx.NOW
    state_mod.save(machine.stack.state_dir, current)

    healthy, rows = machine.check()
    assert not healthy
    doc = machine.status()
    words = {"migrate": "A migrate didn't finish", "undo": "An undo didn't finish"}[what]
    for said in (rows["stores"], "\n".join(doc["fix"]), machine.shown(doc), machine.listed()):
        assert words in said and "embeddington releases migrate --undo" in said
        assert "is gone" not in said and "embeddington update" not in said
        assert "choose Repair" not in said and "releases add" not in said
    assert doc["releases"]["unfinished"] == what
    [card] = machine.repair()["errors"]
    assert card["code"] == "EMB-96"


@pytest.mark.parametrize("what", ["migrate", "undo"])
def test_nothing_that_would_be_refused_is_advised_before_a_migrate_is_finished(install, what):
    """An update, and the add of a release that isn't held yet, are both turned away then."""
    machine = install("a", "b")
    current = state_mod.load(machine.stack.state_dir)
    current.migrate_backup = "migrate-x"
    if what == "undo":
        current.migrated_at = current.undo_started = fx.NOW
    current.held["b"].cursor = None
    current.held["a"].last_update = {
        "at": fx.NOW,
        "outcome": "failed",
        "error_code": "URLError",
        "repeats": 3,
    }
    state_mod.save(machine.stack.state_dir, current)
    machine.marker("c").write_text("{}\n")
    machine.b.deps["read_update_record"] = lambda: {
        "at": "2026-01-01T00:00:00+00:00",
        "pull": "ok",
    }
    _healthy, rows = machine.check()
    assert rows["cursor"] == "no cursor yet for b"
    doc = machine.status()
    assert doc["updates"]["tier"] == "very-stale"  # it is old, and that isn't what to mend first
    assert not [line for line in doc["fix"] if "embeddington update" in line]
    said = machine.listed()
    assert "partial data" not in said and "releases add" not in said


def test_a_change_to_a_whole_install_doesnt_make_it_unhealthy(install):
    """Nor is the lock looked at, which could turn away a change that starts just then."""
    machine = install("a", "b")
    with install_lock(machine.stack.state_dir):
        assert machine.check()[0]
        assert machine.status()["releases"]["running"] is False


@pytest.mark.parametrize(
    ("how", "says"),
    [
        ("gone", "The data of a is gone from your stores. Downloading it again"),
        ("add", "a is incomplete: its last add didn't finish. Downloading it again"),
    ],
)
def test_a_repair_says_why_it_downloads_a_release_again(install, how, says):
    machine = install("a", "b")
    machine.put("a", how)
    machine.repair()
    assert says in " ".join(machine.b.ctx.console.file.getvalue().split())


@pytest.mark.parametrize("how", ["update", "refill", "finish", "install", "add"])
@pytest.mark.parametrize("helps", [True, False, None])
def test_a_card_that_gets_its_releases_name_keeps_its_word_on_a_repair(how, helps):
    err = SetupError("EMB-44", "It failed.", "Do this.", repair=helps)
    assert release_import._named_card("a", err, how=how).repair is helps


def test_a_release_that_is_being_added_now_isnt_told_as_one_that_stopped(install):
    """Home reads the status while the app's own update runs."""
    machine = install("a", "b")
    machine.put("a", "add")
    with install_lock(machine.stack.state_dir):
        healthy, rows = machine.check()
        doc = machine.status()
        assert not healthy and "a change to your releases is running" in rows["stores"]
        assert not any("incomplete" in line or "gone" in line for line in doc["fix"])
        assert doc["releases"]["incomplete"] == [] and doc["releases"]["emptied"] is None
        assert "running" in machine.shown(doc)
    assert machine.status()["releases"]["incomplete"] == ["a"]


def test_an_incomplete_release_is_told_also_when_the_stores_dont_answer(install):
    """Its marker is a file: no store has to answer for it."""
    machine = install("a", "b")
    machine.put("a", "add")
    machine.put("b", "gone")
    machine.stack.live.server_error = (503, "starting", 503)
    doc = machine.status()
    assert (doc["releases"]["incomplete"], doc["releases"]["emptied"]) == (["a"], None)
    assert "a is incomplete" in "\n".join(doc["fix"]) and not machine.check()[0]


# --- whether a repair helps ----------------------------------------------------------------


@pytest.mark.parametrize("how", ["gone", "add"])
def test_the_nightly_card_has_the_repair_button_only_when_a_repair_helps(install, how):
    machine = install("a", "b")
    machine.put("a", how)
    machine.put("b", how)
    machine.offer("a")
    assert machine.nightly()[0] == 1
    found = {}
    for card in cards.recent_cards(machine.stack.state_dir):
        name = "a" if re.search(r"\ba\b (is|has)|of a is", card["summary"]) else "b"
        found.setdefault(name, repair_helps(card["code"], card["flow"], card["repair"]))
    assert found == {"a": True, "b": False}


def test_a_store_that_didnt_answer_has_the_button_and_the_next_repair_ends_well(install):
    machine = install("a")
    machine.stack.live.server_error = (503, "starting", 503)
    [card] = machine.repair()["errors"]
    assert card["code"] == "EMB-44" and repair_helps(card["code"], "repair", card["repair"])
    machine.stack.live.server_error = None
    assert machine.repair()["exit_code"] == 0


def test_an_empty_single_release_install_has_no_button_and_keeps_its_advice():
    with pytest.raises(SetupError) as exc:
        import_step.proof_of_life(lambda: 0, lambda: 5, lambda: None)
    card = cards.card(exc.value)
    assert "--force-baseline" in card["fix"]
    assert not repair_helps(card["code"], "install", card["repair"])


def test_an_install_that_holds_no_release_is_told_to_add_one():
    with pytest.raises(SetupError) as exc:
        import_step.proof_of_life(lambda: 0, lambda: 0, lambda: ())
    assert "force-baseline" not in exc.value.fix
    assert "embeddington releases list" in exc.value.fix


def test_a_card_of_an_older_version_goes_by_its_code_and_emb44_has_no_button():
    """It has no field. The version that wrote it knew no repair that fills a store."""
    assert repair_helps("EMB-41", "update") and repair_helps("EMB-41", "update", None)
    assert not repair_helps("EMB-44", "update") and not repair_helps("EMB-44", "update", "yes")
    assert repair_helps("EMB-44", "update", True) and not repair_helps("EMB-41", "update", False)
    assert not repair_helps("EMB-44", "release-add", True)


def test_the_cause_of_a_failed_fill_keeps_what_it_says_about_a_repair(install):
    machine = install("a", "b")
    machine.put("a", "gone")
    feed = copy.copy(machine.stack.feeds["a"])
    del machine.stack.feeds["a"]
    [card] = machine.repair()["errors"]
    assert card["code"] == "EMB-41" and repair_helps(card["code"], "repair", card["repair"])
    machine.stack.set_feed(feed)
    assert machine.repair()["exit_code"] == 0
