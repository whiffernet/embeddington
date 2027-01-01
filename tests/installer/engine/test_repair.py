"""What a repair started from the app can fix: the proof behind `installer.errors.REPAIRABLE`.

The app runs ``embeddington install --answer mode=repair``. Each test here breaks a machine made
of fakes, takes the error card of that failure, and drives `apply_install` over it as that
command does. A code is in the set only when the repair then ends clean. Where it doesn't, the
code is left out and a test shows what the repair does instead.

Nothing real is touched: the stores, the release feed, the containers and the commands are the
fakes of the install's own tests.
"""

import dataclasses

import pytest

from consumer.releases import state as release_state
from installer import cli, docker_ladder, errors, import_step, stack
from installer.engine import cards
from installer.engine.progress import INSTALL_STEPS
from installer.errors import REPAIRABLE, SetupError, repair_helps
from installer.runner import RunResult
from installer.state import InstallState
from tests.installer.conftest import FakeRun
from tests.installer.engine.test_apply import (  # noqa: F401 - box is a fixture
    apply,
    box,
    make_existing,
    mcp_adds,
)
from tests.installer.engine.test_release_changes import sized_stack
from tests.installer.test_cli import ALL_GOOD, console
from tests.installer.test_release_wizard import real_import
from tests.releases import fixtures as fx
from tests.releases.test_update import _deletes_in_a, _with_diffs

REPAIR = ("mode=repair",)
STACK_DOWN = InstallState(True, False, False, False, True, True)
EMBED_DOWN = InstallState(True, True, False, False, True, True)


def codes(doc):
    return [card["code"] for card in doc["errors"]]


def journaled(b):
    """The newest card of the errors list, as the app's Errors tab gets it."""
    return cards.recent_cards(b.ctx.state_dir())[0]


def clean(doc):
    return (doc["exit_code"], doc["errors"]) == (0, []) and any(
        line.startswith("Repaired embeddington") for line in doc["receipt"]
    )


@pytest.fixture
def broken(box):  # noqa: F811 - the fixture imported above
    """An install on fakes, in the state given, with a usable ``consumer/.env``."""

    def make(state=ALL_GOOD, **how):
        b = box(state=state, **how)
        on_path = {**b.ctx.env, "PATH": str(b.ctx.home / ".local" / "bin")}
        b.ctx = dataclasses.replace(b.ctx, env=on_path)  # else a PATH change waits after each run
        make_existing(b)
        (b.ctx.repo_root / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={fx.CANARY}\n")
        return b

    return make


def test_a_repair_reports_the_installs_steps_in_order(broken):
    from installer.engine import plan

    b, seen = broken(), []
    doc = plan.build_install_plan(b.ctx, launcher=False)
    result = plan.apply_install(
        b.ctx,
        doc,
        plan.parse_answers(doc, list(REPAIR)),
        deps=b.deps,
        on_step=lambda step, state, _detail: seen.append((step, state)),
    )
    assert clean(result)
    assert [step for step, state in seen if state == "start"] == list(INSTALL_STEPS)
    assert {step for step, _state in seen} == set(INSTALL_STEPS)


@pytest.fixture
def nightly(monkeypatch):
    """The runs of this test have nobody at them, as the nightly update has."""
    from installer.engine import levels

    for name in ("CLAUDECODE", "EMBEDDINGTON_ACTOR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(levels, "is_interactive", lambda *_a: False)

    def run(b):
        return cli.main(["--yes"], console=console(), deps=b.deps, input_fn=lambda: "")

    return run


# ---- in the set ----------------------------------------------------------------------------


def test_emb31_containers_that_did_not_start_are_started_by_a_repair(broken):
    b = broken(STACK_DOWN)
    said = iter([RunResult(1, "", "no space left on device"), RunResult(0, "", "")])
    ups = []

    def run(cmd, **_kw):
        if list(cmd)[:3] == ["docker", "compose", "up"]:
            ups.append(cmd)
            return next(said)
        return RunResult(0, "", "")

    b.deps["compose_up"] = lambda _console: stack.compose_up(run, b.ctx.repo_root / "consumer")

    assert codes(apply(b, *REPAIR)) == ["EMB-31"]
    card = journaled(b)
    assert repair_helps(card["code"], card["flow"])
    assert clean(apply(b, *REPAIR))
    assert len(ups) == 2


@pytest.mark.parametrize(
    "argv, flow",
    [
        (["--update", "--yes"], "update"),
        (["--yes"], "install"),  # what the nightly run starts, and how the journal names it
        (["--start", "--yes"], "start"),
    ],
)
def test_emb31_of_a_failed_build_is_tried_again_while_the_old_containers_run(broken, argv, flow):
    """A build that fails leaves the containers of the build before it running."""
    b = broken(ALL_GOOD)
    b.rec.fail_at = "compose"
    assert cli.main(argv, console=console(), deps=b.deps, input_fn=lambda *_a: "") == 1
    card = journaled(b)
    assert (card["code"], card["flow"]) == ("EMB-31", flow)
    assert repair_helps(card["code"], card["flow"])
    b.rec.fail_at = None
    b.rec.order.clear()
    assert clean(apply(b, *REPAIR))
    assert b.rec.order.count("compose") == 1


def test_emb32_a_search_model_that_did_not_come_up_is_started_and_awaited_again(broken):
    b = broken(EMBED_DOWN)
    clock, ups = [0.0], []
    b.deps["compose_up"] = lambda _console: ups.append("up")

    def http_get(url, *_a, **_kw):
        if ":8100" in url and len(ups) < 2:
            raise ConnectionError("refused")
        return 200, "{}"

    def sleep(seconds):
        clock[0] += seconds

    b.deps["wait_for_services"] = lambda console: stack.wait_for_services(
        console, http_get, sleep=sleep, clock=lambda: clock[0]
    )

    assert codes(apply(b, *REPAIR)) == ["EMB-32"]
    card = journaled(b)
    assert repair_helps(card["code"], card["flow"])
    assert clean(apply(b, *REPAIR))
    assert ups == ["up", "up"]


def _release_install(b, tmp_path, *held):
    """Give ``b`` the real import on fake stores holding ``held``, and the real last check."""
    held_stack = sized_stack(tmp_path / "stack", *held)
    b.deps["run_import"] = real_import(held_stack, tmp_path)

    def gone():
        return import_step.emptied_releases(
            held_stack.state_dir, held_stack.qdrant, held_stack.arango
        )

    def troubles():
        return import_step.release_troubles(held_stack.state_dir, gone)

    b.deps["proof_of_life"] = lambda _console, **how: import_step.proof_of_life(
        held_stack.qdrant.point_count, held_stack.arango.entity_count, troubles, **how
    )
    return held_stack


@pytest.mark.parametrize("held", [("a",), ("a", "b")])
def test_emb44_a_repair_fills_stores_that_were_emptied(broken, tmp_path, nightly, held):
    """The nightly update only says it, with the card whose Repair brings the data back."""
    b = broken()
    held_stack = _release_install(b, tmp_path, *held)
    assert clean(apply(b, *REPAIR))
    whole = held_stack.tagging()
    held_stack.qclient.points.clear()

    assert nightly(b) == 1
    assert held_stack.qclient.points == {}
    card = journaled(b)
    assert card["code"] == "EMB-44" and repair_helps(card["code"], card["flow"], card["repair"])

    doc = apply(b, *REPAIR)
    assert clean(doc) and held_stack.tagging() == whole
    said = f"Your data was brought up to date: {', '.join(f'{n} (downloaded again)' for n in held)}"
    assert any(line.startswith(said) for line in doc["receipt"])
    assert clean(apply(b, *REPAIR)) and nightly(b) == 0


def _update_by_hand(b, monkeypatch):
    from installer.engine import levels

    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setattr(levels, "is_interactive", lambda *_a: True)
    return cli.main(["--update", "--yes"], console=console(), deps=b.deps, input_fn=lambda: "")


def _watch_baselines(monkeypatch, stack):
    """A callable that names the releases whose baseline was downloaded from here on, sorted."""
    real, made = stack.fetcher, []

    def fetcher():
        made.append(real())
        return made[-1]

    monkeypatch.setattr(stack, "fetcher", fetcher)
    baselines = {
        f"/feed-{release}/{name}": release
        for release, feed in stack.feeds.items()
        for name in [feed.manifest["baselines"][-1]["assets"]["qdrant"]]
    }

    def downloaded():
        urls = [url for one in made for url in one.requested]
        return sorted(r for url in urls for end, r in baselines.items() if url.endswith(end))

    return downloaded


@pytest.mark.parametrize("gone", [True, False])
def test_an_update_beside_a_starting_store_downloads_only_what_is_really_gone(
    broken, tmp_path, monkeypatch, gone
):
    """The first of the import's two attempts can't tell, so only the second one may fill."""
    b = broken()
    held_stack = _release_install(b, tmp_path, "a", "b")
    if gone:
        points = held_stack.qclient.points
        for key in [k for k, p in points.items() if p["payload"]["release"] == "b"]:
            del points[key]
    held_stack.live.server_error = (503, "starting", 503)
    downloaded = _watch_baselines(monkeypatch, held_stack)
    before_the_second = []

    def settled(_seconds):
        before_the_second.append(downloaded())
        held_stack.live.server_error = None

    doc = apply(b, *REPAIR)  # it has one attempt
    assert codes(doc) == ["EMB-44"] and "could not query" in doc["errors"][0]["summary"]
    assert downloaded() == []

    monkeypatch.setattr(cli.time, "sleep", settled)
    assert _update_by_hand(b, monkeypatch) == 0
    assert before_the_second == [[]]
    assert downloaded() == (["b"] if gone else [])


def test_a_release_filled_in_the_first_attempt_isnt_filled_again_in_the_second(
    broken, tmp_path, monkeypatch
):
    b = broken()
    held_stack = _release_install(b, tmp_path, "a", "b")
    held_stack.qclient.points.clear()
    downloaded = _watch_baselines(monkeypatch, held_stack)
    proof, asked = b.deps["proof_of_life"], []

    def settling(console, **how):
        asked.append(how)
        if len(asked) == 1:
            raise SetupError("EMB-44", "could not query the databases", "wait")
        return proof(console, **how)

    b.deps["proof_of_life"] = settling
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    assert _update_by_hand(b, monkeypatch) == 0
    assert len(asked) == 2 and downloaded() == ["a", "b"]


def test_emb44_a_repair_names_a_release_that_is_gone_while_another_is_there(
    broken, tmp_path, monkeypatch
):
    """The issue's trap, where the fill fails: neither store is empty, yet nothing is clean."""
    b = broken()
    held_stack = _release_install(b, tmp_path, "a", "b")
    points = held_stack.qclient.points
    for key in [k for k, p in points.items() if p["payload"]["release"] == "b"]:
        del points[key]
    feed = held_stack.feeds.pop("b")
    doc = apply(b, *REPAIR)
    assert codes(doc) == ["EMB-41"] and doc["errors"][0]["summary"].startswith("The data of b is")
    held_stack.set_feed(feed)
    assert clean(apply(b, *REPAIR))


def _damaged(feed):
    """``feed`` with every file it serves cut short, so none matches its checksum."""
    return dataclasses.replace(feed, assets={n: d[:-1] for n, d in feed.assets.items()})


@pytest.mark.parametrize("code", ["EMB-41", "EMB-42"])
def test_a_release_that_did_not_download_is_fetched_again_by_a_repair(broken, tmp_path, code):
    """An install chose two releases and the second one's download failed."""
    from installer import pending_adds

    b = broken()
    held_stack = _release_install(b, tmp_path, "a")
    whole = held_stack.feeds["b"]
    if code == "EMB-41":
        del held_stack.feeds["b"]
    else:
        held_stack.set_feed(_damaged(whole))
    pending_adds.write(held_stack.state_dir, ["b"])

    failed = apply(b, *REPAIR)
    assert codes(failed) == [code] and failed["exit_code"] == 1
    card = journaled(b)
    assert repair_helps(card["code"], card["flow"])
    held_stack.set_feed(whole)
    assert clean(apply(b, *REPAIR))
    assert set(release_state.load(held_stack.state_dir).held) == {"a", "b"}


def test_a_held_release_an_update_could_not_download_is_updated_by_a_repair(broken, tmp_path):
    b = broken()
    held_stack = _release_install(b, tmp_path, "a")
    feed = held_stack.feeds.pop("a")
    assert codes(apply(b, "mode=update")) == ["EMB-41"]
    card = journaled(b)
    assert card["flow"] == "update" and repair_helps(card["code"], card["flow"])
    held_stack.set_feed(feed)
    assert clean(apply(b, *REPAIR))


# ---- left out ------------------------------------------------------------------------------


def test_emb21_a_repair_does_not_start_a_container_runtime(broken):
    """It waits for a person to start it and ends in the same card: no button beside that one."""
    b = broken()
    down = FakeRun([RunResult(1, "", "Cannot connect to the Docker daemon")] * 200)
    b.deps["ensure_docker"] = lambda console, assume_yes, input_fn: docker_ladder.ensure_docker(
        console,
        down,
        platform="linux",
        assume_yes=assume_yes,
        input_fn=input_fn,
        which=lambda name: f"/usr/bin/{name}",
        sleep=lambda _s: None,
        exists=lambda _p: False,
        env={},
        home=b.ctx.home,
    )
    assert codes(apply(b, *REPAIR)) == ["EMB-21"]
    assert "compose" not in b.rec.order
    assert "EMB-21" not in REPAIRABLE


def test_a_failed_add_by_hand_is_not_offered_a_repair():
    """Nothing records that add, so a repair doesn't do it again."""
    assert not repair_helps("EMB-41", "release-add")
    assert not repair_helps("EMB-41", None)


# ---- what the app's question says about Claude ----------------------------------------------


def test_a_repair_connects_a_claude_code_that_was_turned_down_before(broken):
    b = broken()
    assert clean(apply(b, *REPAIR, "claude_code=no"))
    assert mcp_adds(b.run) == []
    assert clean(apply(b, *REPAIR))
    assert len(mcp_adds(b.run)) == 1


# ---- a repair that also brought newer data ---------------------------------------------------


def _said_of_the_data(doc):
    return [line for line in doc["receipt"] if line.startswith("Your data was brought up to date")]


def _imported(*rows, still_to_add=()):
    """The import's result on the feeds per release; a row is ``(release, outcome, applied)``."""
    card = SetupError("EMB-41", "The download failed.", "Run it again.")
    outcomes = [
        {"release": name, "outcome": outcome, "applied": applied, "mode": "pinned"}
        | {"card": card if outcome == "failed" else None}
        for name, outcome, applied in rows
    ]
    doc = {"outcomes": outcomes, "still_to_add": list(still_to_add)}
    return {"mode": "releases", "applied": 0, "cursor": None, "releases": doc}


def test_a_repair_applies_what_was_published_since_and_says_so_once(broken, tmp_path):
    b = broken()
    held_stack = _release_install(b, tmp_path, "a")
    assert _said_of_the_data(apply(b, *REPAIR)) == []
    before = held_stack.qdrant.point_count()
    _with_diffs(held_stack, tmp_path, "a", _deletes_in_a())
    repaired = apply(b, *REPAIR)
    assert clean(repaired) and held_stack.qdrant.point_count() == before - 1
    assert _said_of_the_data(repaired) == ["Your data was brought up to date: a (1 update)."]
    assert _said_of_the_data(apply(b, *REPAIR)) == []


def test_a_repair_names_the_new_current_release_it_added(broken, tmp_path):
    """The install follows the current release, and a newer one became it."""
    b = broken()
    held_stack = _release_install(b, tmp_path, "b")  # it follows, and the feed's current is a
    repaired = apply(b, *REPAIR)
    assert clean(repaired) and set(release_state.load(held_stack.state_dir).held) == {"a", "b"}
    assert _said_of_the_data(repaired) == ["Your data was brought up to date: a (added)."]
    assert _said_of_the_data(apply(b, *REPAIR)) == []


def test_a_repair_that_finishes_the_install_s_own_adds_names_none_as_new(broken, tmp_path):
    """Its first add had failed: that is the repair, not newer data."""
    from installer import pending_adds

    b = broken()
    held_stack = _release_install(b, tmp_path, "a")
    pending_adds.write(held_stack.state_dir, ["b"])
    repaired = apply(b, *REPAIR)
    assert clean(repaired) and set(release_state.load(held_stack.state_dir).held) == {"a", "b"}
    assert _said_of_the_data(repaired) == []


BRAZIL, ZURICH = ("brazil", "updated", 2), ("zurich", "updated", 1)


@pytest.mark.parametrize(
    "result, said",
    [
        (_imported(BRAZIL, ZURICH), ": brazil (2 updates), zurich (1 update)."),
        (_imported(("brazil", "up-to-date", 0), ZURICH), ": zurich (1 update)."),
        (_imported(("brazil", "up-to-date", 0)), None),
        (_imported(("australia", "failed", 0), BRAZIL), ": brazil (2 updates)."),
        (_imported(("australia", "failed", 1)), None),  # it broke off after its first update
        (_imported(ZURICH, ("brazil", "added", 1)), ": zurich (1 update), brazil (added)."),
        (_imported(("brazil", "added", 0)), ": brazil (added)."),
        # What the first install chose and couldn't add: it wasn't there to bring up to date.
        (_imported(("australia", "added", 1), still_to_add=["australia"]), None),
        ({"mode": "diffs", "applied": 2, "cursor": "abc"}, " (2 updates)."),
        ({"mode": "diffs", "applied": 1, "cursor": "abc"}, " (1 update)."),
        ({"mode": "up_to_date", "applied": 0, "cursor": "abc"}, None),
        ({"mode": "baseline", "applied": 0, "cursor": "abc"}, " (a new baseline)."),
        ({"mode": "baseline", "applied": 2, "cursor": "abc"}, " (a new baseline, 2 updates)."),
    ],
)
def test_a_repair_says_when_it_brought_newer_data(broken, result, said):
    b = broken()
    b.deps["run_import"] = lambda *_a, **_k: result
    lines = [] if said is None else ["Your data was brought up to date" + said]
    assert _said_of_the_data(apply(b, *REPAIR)) == lines
    assert _said_of_the_data(apply(b, "mode=update")) == []


@pytest.mark.parametrize(
    "result, said",
    [
        (_imported(BRAZIL, ("zurich", "added", 0)), ": brazil (2 updates), zurich (added)."),
        ({"mode": "baseline", "applied": 0, "cursor": "abc"}, " (a new baseline)."),
    ],
)
def test_a_repair_that_stops_after_it_brought_newer_data_says_so_too(broken, result, said):
    b = broken()
    b.deps["run_import"] = lambda *_a, **_k: result
    b.rec.fail_at = "proof"
    doc = apply(b, *REPAIR)
    assert doc["exit_code"] == 1 and not clean(doc)
    assert _said_of_the_data(doc) == ["Your data was brought up to date" + said]


def test_a_repair_whose_import_fails_claims_nothing_about_the_data(broken):
    """It can have applied some of the updates; which ones, nothing tells."""
    b = broken()
    b.rec.fail_at = "import"
    doc = apply(b, *REPAIR)
    assert doc["exit_code"] == 1 and _said_of_the_data(doc) == []


# ---- a Qdrant that gets its key from a repair ------------------------------------------------


@pytest.mark.parametrize("ends", [0, 1], ids=["clean", "stopped-later"])
def test_a_repair_that_gives_qdrant_its_key_says_so_in_the_receipt(broken, ends):
    """An install from before the key: other programs that use Qdrant need it from now on."""
    b = broken()
    b.deps["compose_up"] = lambda _console: True
    told = []
    b.deps["key_note_told"] = lambda: told.append(True)
    b.rec.fail_at = "wait" if ends else None
    doc = apply(b, *REPAIR)
    assert doc["exit_code"] == ends
    assert doc["receipt"].count(stack.KEY_NOTE) == 1 and told == [True]


def test_a_repair_that_makes_no_key_does_not_mention_one(broken):
    b = broken()
    b.deps["compose_up"] = lambda _console: False
    assert stack.KEY_NOTE not in apply(b, *REPAIR)["receipt"]


# ---- a run the app didn't start ------------------------------------------------------------


@pytest.mark.parametrize("mode", ["update", "repair"])
def test_a_run_outside_the_app_stops_a_repair_as_it_stops_an_update(broken, tmp_path, mode):
    """The nightly update has the install: the run says so on a card, and changes no data."""
    b = broken()
    held_stack = _release_install(b, tmp_path, "a")
    before = release_state.load(held_stack.state_dir)
    with fx.lock_held_by_another_process(held_stack.state_dir):
        doc = apply(b, f"mode={mode}")
    assert (doc["exit_code"], codes(doc)) == (1, ["EMB-94"])
    assert release_state.load(held_stack.state_dir) == before


# ---- the set itself ------------------------------------------------------------------------


def test_the_set_holds_registered_codes_and_nothing_unproven():
    """EMB-44 isn't in it: its card says itself whether a repair helps."""
    assert REPAIRABLE == {"EMB-31", "EMB-32", "EMB-41", "EMB-42"}
    assert REPAIRABLE <= set(errors.CODES)


@pytest.mark.parametrize("flow", ["install", "update", "repair", "start"])
def test_a_repair_is_offered_for_the_runs_it_does_again(flow):
    assert repair_helps("EMB-32", flow)
    assert not repair_helps("EMB-99", flow)


# ---- an install that isn't complete ------------------------------------------------------


def test_a_repair_of_an_unfinished_install_is_refused_as_an_answer(box):  # noqa: F811
    """What the app gets there; it says it in words a person can use (`_repair_widgets`)."""
    with pytest.raises(SetupError) as exc:
        apply(box(state=STACK_DOWN), *REPAIR)
    assert exc.value.code == "EMB-73"
