"""A "no" said while installing is kept, and no unattended update asks again (issue 246).

The releases, the PATH line and the nightly update can each be turned down: in the app or with
``--answers`` (both go through the plan), or at the wizard's prompts. Every store, feed,
crontab and profile here is a fake.
"""

import copy
import io

import pytest
from rich.console import Console

from consumer.releases.index import parse_index
from installer import cli, declined
from installer.engine import changes, pending, plan, settings
from tests.installer.conftest import FakeRun
from tests.installer.engine.test_apply import NIGHTLY, apply, box, plan_doc  # noqa: F401
from tests.installer.engine.test_nightly_choice import CrontabRun, saved, schedules, update
from tests.installer.engine.test_plan import with_index
from tests.installer.engine.test_release_changes import sized_legacy, use, wiring
from tests.installer.engine.test_release_verbs import rig  # noqa: F401
from tests.installer.test_import_step_releases import _fresh, _killed_on, _never, _run
from tests.releases import fixtures as fx


def quiet():
    return Console(file=io.StringIO(), force_terminal=False, width=200)


def no_to(state_dir, name):
    return declined.stands(state_dir, "release-add", {"release": name})


# --- the record ---


def test_a_no_stands_for_exactly_what_was_turned_down(tmp_path):
    declined.said_no(tmp_path, "release-add", {"release": "b"}, {"release": "c"})

    assert no_to(tmp_path, "b") and no_to(tmp_path, "c")
    assert not no_to(tmp_path, "a")
    assert not declined.stands(tmp_path, "release-readd", {"release": "b"})
    assert not declined.stands(tmp_path, "path-entry", {})


def test_a_later_yes_ends_the_no_and_leaves_the_others(tmp_path):
    declined.said_no(tmp_path, "release-add", {"release": "b"}, {"release": "c"})
    declined.said_no(tmp_path, "path-entry", {})

    declined.said_yes(tmp_path, "release-add", {"release": "b"})

    assert not no_to(tmp_path, "b")
    assert no_to(tmp_path, "c") and declined.stands(tmp_path, "path-entry", {})


@pytest.mark.parametrize(
    "text",
    ["not json", "[]", '{"declined": 3}', '{"declined": [3, {"kind": 1}, {"kind": "x"}]}'],
)
def test_a_damaged_record_is_no_record(tmp_path, text):
    declined.path(tmp_path).write_text(text)
    assert not no_to(tmp_path, "b")
    declined.said_no(tmp_path, "release-add", {"release": "b"})
    assert no_to(tmp_path, "b")


def test_a_record_that_cannot_be_written_never_fails_the_run(tmp_path):
    in_the_way = tmp_path / "state"
    in_the_way.write_text("a file where the state folder should be")
    declined.said_no(in_the_way, "path-entry", {})
    declined.said_yes(in_the_way, "path-entry", {})
    assert not declined.stands(in_the_way, "path-entry", {})


def test_nothing_is_written_when_nothing_was_turned_down(tmp_path):
    declined.said_no(tmp_path, "release-add")
    declined.said_yes(tmp_path, "release-add", {"release": "b"})
    assert list(tmp_path.iterdir()) == []


# --- the releases left out of an install ---


def installed(tmp_path, **kw):
    """A fresh install of the fixture's releases (a, the current one, and b)."""
    stack, legacy = _fresh(tmp_path)
    _run(
        tmp_path / "install",
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        **kw,
    )
    return stack


def offered_by_an_update(ctx, stack, tmp_path):
    """The releases an unattended update leaves waiting for a person."""
    result = _run(tmp_path / "update", stack.state_dir, release_wiring_fn=lambda: wiring(stack))
    queue = cli._ProposalQueue(lambda: ctx)
    cli._after_releases(quiet(), {"propose": queue.propose}, result, flow="update")
    waiting = pending.list_proposals(ctx)
    assert len(queue.waiting()) == len(waiting)
    return [p.params["release"] for p in waiting if p.kind == "release-add"]


def with_a_newer_release(stack):
    """The feed starts to offer c, which no install could have turned down before."""
    doc = copy.deepcopy(fx.INDEX_DOC)
    doc["releases"].append({**doc["releases"][-1], "name": "c", "label": "Gamma"})
    stack.index = parse_index(doc)


@pytest.mark.parametrize(
    "choice",
    [{"releases": "a"}, {"choose_releases": lambda _index: ["a"]}],
    ids=["answers", "picker"],
)
def test_a_release_left_out_of_the_install_is_not_offered_again(
    ctx_factory, tmp_path, monkeypatch, choice
):
    stack = installed(tmp_path, **choice)
    use(monkeypatch, stack)
    ctx = ctx_factory(assume_yes=True)
    assert ctx.state_dir() == stack.state_dir

    assert offered_by_an_update(ctx, stack, tmp_path) == []


def test_a_release_that_came_after_the_install_is_still_offered(ctx_factory, tmp_path, monkeypatch):
    stack = installed(tmp_path, releases="a")
    with_a_newer_release(stack)
    use(monkeypatch, stack)

    assert offered_by_an_update(ctx_factory(assume_yes=True), stack, tmp_path) == ["c"]


@pytest.mark.parametrize("choice", [{}, {"releases": "all"}], ids=["nobody-chose", "all"])
def test_taking_every_release_turns_nothing_down(tmp_path, choice):
    stack = installed(tmp_path, **choice)
    assert not declined.path(stack.state_dir).exists()


def test_an_install_that_stopped_part_way_still_knows_what_was_left_out(tmp_path):
    stack, legacy = _fresh(tmp_path)
    _killed_on(tmp_path, stack, legacy, "a", releases="a")
    assert no_to(stack.state_dir, "b")

    _run(
        tmp_path / "next",
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        choose_releases=_never,
    )
    assert no_to(stack.state_dir, "b") and not no_to(stack.state_dir, "a")


def test_a_release_that_came_while_an_install_was_stopped_was_never_turned_down(tmp_path):
    stack, legacy = _fresh(tmp_path)
    _killed_on(tmp_path, stack, legacy, "a", releases="a")
    with_a_newer_release(stack)

    _run(
        tmp_path / "next",
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        choose_releases=_never,
    )
    assert no_to(stack.state_dir, "b") and not no_to(stack.state_dir, "c")


def test_choosing_it_in_a_new_install_ends_the_no(tmp_path):
    stack, legacy = _fresh(tmp_path)
    declined.said_no(stack.state_dir, "release-add", {"release": "a"}, {"release": "b"})
    _run(
        tmp_path / "install",
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        releases="b",
    )
    assert not no_to(stack.state_dir, "b") and no_to(stack.state_dir, "a")


# --- the releases a person dropped, added or left out of a move ---


def test_a_dropped_release_is_not_offered_again_until_it_is_added(rig):  # noqa: F811
    stack = rig.held("a", "b")
    dropped = rig.run("releases", "drop", "b", interactive=True, answer="y")
    assert dropped.code == 0, dropped.said
    assert no_to(stack.state_dir, "b")

    added = rig.run("releases", "add", "b", interactive=True, answer="y")
    assert added.code == 0, added.said
    assert not no_to(stack.state_dir, "b")


def test_a_drop_nobody_approved_turns_nothing_down(rig):  # noqa: F811
    stack = rig.held("a", "b")
    rig.run("releases", "drop", "b", interactive=True, answer="n")
    rig.run("releases", "drop", "b", "--yes")
    assert not no_to(stack.state_dir, "b")


def test_a_release_taken_off_the_ones_still_to_add_is_not_offered_again(rig):  # noqa: F811
    from installer import pending_adds

    stack = rig.held("a")
    pending_adds.write(stack.state_dir, ["b"])
    assert rig.run("releases", "drop", "b", interactive=True).code == 0
    assert no_to(stack.state_dir, "b")


@pytest.mark.parametrize(("releases", "left_out"), [("b", ["a"]), ("all", [])])
def test_the_releases_a_move_leaves_out_are_not_offered_again(
    ctx_factory, tmp_path, monkeypatch, releases, left_out
):
    stack, fakes = sized_legacy(tmp_path)
    use(monkeypatch, stack, fakes)
    ctx = ctx_factory(interactive=True, input_fn=lambda: "y")
    changes.REGISTRY["release-migrate"].apply(ctx, {"releases": releases})
    assert [name for name in ("a", "b") if no_to(stack.state_dir, name)] == left_out


# --- an offer rejected in Pending ---


def offer(ctx, kind, params):
    """What an unattended update does with an offer: the id it waits under, or None."""
    return cli._ProposalQueue(lambda: ctx).propose(kind, params, "")


def test_a_rejected_release_stays_away_when_the_install_changes(rig):  # noqa: F811
    """The queue knew a rejection only while everything else was as it had been."""
    rig.held("a")
    with_a_newer_release(rig.stack)
    ctx = rig._make_ctx(assume_yes=True)
    gamma = {"release": "c"}
    pending.reject(ctx, offer(ctx, "release-add", gamma))
    assert offer(ctx, "release-add", gamma) is None

    added = rig.run("releases", "add", "b", interactive=True, answer="y")
    assert added.code == 0, added.said
    assert offer(ctx, "release-add", gamma) is None


def test_a_rejected_drop_stays_away_when_an_update_brings_new_documents(rig):  # noqa: F811
    stack = rig.held("a", "b")
    ctx = rig._make_ctx(assume_yes=True)
    pending.reject(ctx, offer(ctx, "release-drop", {"release": "b"}))

    one = next(p for p in stack.qclient.points.values() if p["payload"]["release"] == "b")
    stack.qclient.points["one-more"] = {**copy.deepcopy(one), "id": "one-more"}
    assert offer(ctx, "release-drop", {"release": "b"}) is None


def test_a_rejected_repair_is_offered_again_once_things_change(ctx_factory):
    """Only a no to having something lasts: what may be broken by then is worth asking about."""
    ctx = ctx_factory()
    pending.reject(ctx, pending.propose(ctx, "schedule-install", {"time": "06:00"}, why="").id)
    assert not declined.stands(ctx.state_dir(), "schedule-install", {"time": "06:00"})
    assert "release-readd" not in declined.LASTING


def test_approving_a_change_ends_the_no_to_it(ctx_factory):
    ctx = ctx_factory(run=FakeRun(), interactive=True, input_fn=lambda: "y")
    pending.reject(ctx, pending.propose(ctx, "path-entry", {}, why="").id)
    assert declined.stands(ctx.state_dir(), "path-entry", {})

    asked_for = pending.propose(ctx, "path-entry", {}, why="")
    assert pending.approve(ctx, asked_for.id).status == "applied"
    assert not declined.stands(ctx.state_dir(), "path-entry", {})


# --- the PATH line ---


def path_entries(ctx):
    return [p for p in pending.list_proposals(ctx) if p.kind == "path-entry"]


def update_offering_the_path_line(ctx):
    """An unattended update on a machine whose PATH doesn't have the command's folder."""
    queue = cli._ProposalQueue(lambda: ctx)
    return queue.propose("path-entry", {}, "Put the embeddington command on your PATH.")


def test_an_unattended_update_leaves_a_turned_down_path_line_alone(ctx_factory):
    ctx = ctx_factory(assume_yes=True, run=FakeRun())
    declined.said_no(ctx.state_dir(), "path-entry", {})
    assert update_offering_the_path_line(ctx) is None
    assert path_entries(ctx) == []


@pytest.mark.parametrize(
    ("answers", "stands"),
    [(["path_entry=no"], True), (["updates=off"], False)],
    ids=["said", "defaulted"],
)
def test_only_a_no_that_was_given_is_kept(box, answers, stands):  # noqa: F811
    b = box()
    doc = plan_doc(b)
    question = next(q for q in doc["questions"] if q["id"] == "path_entry")
    question["default"] = "no"  # so that a default "no" is seen not to count
    plan.apply_install(b.ctx, doc, plan.parse_answers(doc, answers), deps=b.deps)
    assert declined.stands(b.ctx.state_dir(), "path-entry", {}) is stands


def test_a_plans_default_leaves_the_no_standing_and_a_given_yes_ends_it(box):  # noqa: F811
    b = box()
    apply(b, "updates=off", "path_entry=no")
    result = apply(b, "updates=off")  # path_entry comes from the plan's default (yes)
    assert path_entries(b.ctx) == []
    assert any("Not proposed again" in line and "path_entry" in line for line in result["receipt"])

    apply(b, "updates=off", "path_entry=yes")
    [waiting] = path_entries(b.ctx)
    assert update_offering_the_path_line(b.ctx) == waiting.id


@pytest.mark.parametrize(
    ("outcome", "stands"), [("declined", True), ("added", False), ("failed", False)]
)
def test_the_wizards_path_prompt_keeps_the_answer(tmp_path, monkeypatch, outcome, stands):
    from tests.installer.test_cli import FRESH, Recorder, make_deps

    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path))
    if outcome == "added":  # a yes ends an earlier no
        declined.said_no(tmp_path, "path-entry", {})
    deps = make_deps(Recorder(state=FRESH))
    deps["offer_path_entry"] = lambda console, assume_yes, input_fn: outcome
    cli.main([], console=quiet(), deps=deps, input_fn=lambda: "")
    assert declined.stands(tmp_path, "path-entry", {}) is stands


# --- the nightly update ---


def test_a_no_at_the_wizards_prompt_is_not_asked_again_by_an_unattended_update(ctx_factory):
    run = CrontabRun("")
    update(ctx_factory(run=run, interactive=True), answer="n")
    ctx = ctx_factory(run=run, assume_yes=True)
    assert saved(ctx) == "off"

    text, steps = update(ctx, "--yes")
    assert schedules(ctx) == [] and "Waiting for you" not in text
    assert ("updates", "done", None) in steps


def test_a_yes_the_crontab_refused_is_not_a_no(ctx_factory):
    ctx = ctx_factory(run=CrontabRun("", fail_write=True), interactive=True)
    outcome = cli.offer_nightly(quiet(), ctx, assume_yes=False, input_fn=lambda: "y")
    assert outcome == "failed" and saved(ctx) is None


def test_a_no_among_the_answers_is_not_asked_again_by_an_unattended_update(box):  # noqa: F811
    b = box()
    apply(b, "updates=off", "path_entry=no")
    assert saved(b.ctx) == "off"
    assert cli.offer_nightly(quiet(), b.ctx, assume_yes=True, input_fn=_never) == "turned-off"


def test_a_plans_own_off_is_not_a_no(box):  # noqa: F811
    b = box()
    doc = plan_doc(b)
    parsed = plan.parse_answers(doc, ["path_entry=no"])
    plan.apply_install(b.ctx, doc, plan.Answers({**parsed, "updates": "off"}, parsed.given),
                       deps=b.deps)  # fmt: skip
    assert saved(b.ctx) is None


def test_a_live_schedule_is_off_only_once_its_removal_is_approved(box):  # noqa: F811
    b = box(crontab=NIGHTLY)
    apply(b, "updates=off", "path_entry=no")
    assert [p.kind for p in pending.list_proposals(b.ctx)] == ["schedule-remove"]
    assert saved(b.ctx) is None
    assert not settings.nightly_turned_off(b.ctx)


# --- the way back, said where the question is asked ---


def test_each_question_says_how_to_change_your_mind(ctx_factory):
    doc = plan.build_install_plan(with_index(ctx_factory), launcher=False, runtimes=[])
    questions = {q["id"]: q for q in doc["questions"]}
    [off] = [o for o in questions["updates"]["options"] if o["value"] == "off"]
    assert "embeddington settings set updates.enabled on" in off["reason"]
    assert "embeddington releases add NAME" in questions["releases"]["prompt"]


def test_the_receipt_says_what_was_left_out_and_how_to_get_it(tmp_path):
    stack, legacy = _fresh(tmp_path)
    result = _run(
        tmp_path / "install",
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        releases="a",
    )
    text = "\n".join(cli._release_lines(result["releases"], "  Releases:  "))
    assert "left out: b" in text.lower()
    assert "embeddington releases add NAME" in text


def test_the_receipt_of_an_install_with_everything_names_nothing_left_out(tmp_path):
    stack, legacy = _fresh(tmp_path)
    result = _run(
        tmp_path / "install",
        stack.state_dir,
        wiring_fn=legacy,
        release_wiring_fn=lambda: wiring(stack),
        releases="all",
    )
    assert "eft out" not in "\n".join(cli._release_lines(result["releases"], ""))


# --- moving a Mac from cron to launchd (#213) ------------------------------------------


def test_a_rejected_move_lasts_and_turns_nothing_off(ctx_factory):
    run = CrontabRun(NIGHTLY)
    ctx = ctx_factory(run=run, platform="darwin", interactive=True)
    settings.save(ctx, {"updates.enabled": "on"})
    pending.reject(ctx, pending.propose(ctx, "schedule-move", {}, why="").id)
    assert declined.stands(ctx.state_dir(), "schedule-move", {})
    assert saved(ctx) == "on" and run.writes == [] and run.tab == NIGHTLY
    queue = cli._ProposalQueue(lambda: ctx)
    assert queue.propose("schedule-move", {}, "again") is None
    assert pending.list_proposals(ctx) == []
