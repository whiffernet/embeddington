"""The wizard and the release choice (issue 179): never opaque.

A fresh interactive install shows every offered release with its sizes before it asks, takes
all of them on Enter, and lets a person untick some (never the last). The receipts of an
install and an update say what each release did; a failed release gets its card. Every step
is a recording fake (``tests.installer.test_cli``); nothing reaches a store or a network.
"""

import dataclasses
import http.client
from datetime import UTC, datetime, timedelta

import pytest
from rich.console import Console

from consumer.releases.index import parse_index
from installer import cli, errors, release_choice
from tests.installer.test_cli import ALL_GOOD, FRESH, Recorder, make_deps

INDEX = parse_index(
    {
        "schema_version": "1.0",
        "current": "brazil",
        "releases": [
            {
                "name": "brazil",
                "label": "Brazil",
                "status": "current",
                "feed_tag": "feed-brazil",
                "baseline_size_bytes": 628_000_000,
                "disk_estimate_bytes": 2_500_000_000,
            },
            {
                "name": "australia",
                "label": "Australia",
                "status": "frozen",
                "frozen_on": "2026-12-05",
                "feed_tag": "feed-australia",
                "baseline_size_bytes": 609_000_000,
                "disk_estimate_bytes": 2_400_000_000,
            },
            {
                "name": "zurich",
                "label": "Zurich",
                "status": "frozen",
                "frozen_on": "2026-09-27",
                "feed_tag": "feed-zurich",
                "baseline_size_bytes": 498_000_000,
                "disk_estimate_bytes": 2_000_000_000,
            },
        ],
    }
)
ROWS = [
    "This install can hold these ServiceNow releases:",
    "  1  Brazil     current                 628 MB download  ~2.5 GB disk",
    "  2  Australia  frozen since 2026-12-05 609 MB download  ~2.4 GB disk",
    "  3  Zurich     frozen since 2026-09-27 498 MB download  ~2.0 GB disk",
]
ALL_THREE = "All three: 1.7 GB download, about 6.9 GB on disk"


def recording():
    return Console(record=True, width=200)


def answers(*typed):
    """An input_fn that types ``typed`` in turn; asking once more is a test failure."""
    queue = list(typed)

    def read():
        assert queue, "asked for more input than the test typed"
        return queue.pop(0)

    read.left = queue
    return read


def _never_asked():
    raise AssertionError("an unattended run must not read input")


def pick(*typed, assume_yes=False):
    con = recording()
    read = answers(*typed) if not assume_yes else _never_asked
    names = cli._choose_releases(con, INDEX, assume_yes=assume_yes, input_fn=read)
    return names, con.export_text()


# --- the picker ---


def test_the_picker_shows_every_release_with_its_sizes_before_it_asks():
    names, text = pick("")
    lines = text.splitlines()
    start = lines.index(ROWS[0])
    assert lines[start : start + 4] == ROWS
    assert lines.index("Which releases?") > start + 3
    assert f"  a  {ALL_THREE} (default)" in lines
    assert "  p  Pick" in lines
    assert names == ["brazil", "australia", "zurich"]


def test_enter_takes_every_release():
    names, _text = pick("")
    assert names == INDEX.names()


def test_pick_then_untick_three_installs_brazil_and_australia_only():
    names, text = pick("p", "3", "")
    assert names == ["brazil", "australia"]
    assert "  3  [ ] Zurich" in text  # the list shown again, Zurich unticked
    assert "  1  [x] Brazil" in text


def test_the_last_ticked_release_cannot_be_unticked():
    names, text = pick("p", "1", "2", "3", "")
    assert names == ["zurich"]
    assert "At least one release must stay ticked." in text


def test_a_number_that_is_not_listed_is_asked_again():
    names, text = pick("p", "9", "")
    assert names == INDEX.names()
    assert "Type a number from 1 to 3" in text


def test_an_unattended_install_takes_every_release_without_asking():
    names, text = pick(assume_yes=True)
    assert names == INDEX.names()
    assert ROWS[1] in text and "Adding all three." in text


def test_the_all_label_spells_the_count_up_to_ten():
    assert release_choice.count_word(3) == "three"
    assert release_choice.count_word(10) == "ten"
    assert release_choice.count_word(11) == "11"


def test_the_index_url_is_the_one_the_engine_reads():
    from consumer.releases import index as index_mod
    from installer.engine import release_changes

    class Seen:
        def get(self, url):
            self.url = url
            raise FileNotFoundError(url)

    seen = Seen()
    try:
        index_mod.fetch_index(seen, release_changes.FEED_REPO)
    except FileNotFoundError:
        pass
    assert release_choice.INDEX_URL == seen.url


# --- a fresh install through the wizard ---


def _added(names, *, failed=(), card=None):
    rows = []
    for name in names:
        bad = name in failed
        rows.append(
            {
                "release": name,
                "outcome": "failed" if bad else "added",
                "applied": 0,
                "incomplete": False,
                "mode": None if bad else ("follow-current" if name == "brazil" else "pinned"),
                "repeats": 1,
                "card": card if bad else None,
            }
        )
    return {
        "mode": "releases",
        "applied": 0,
        "cursor": None,
        "baseline": None,
        "adopted_from": None,
        "releases": {
            "outcomes": rows,
            "proposals": [],
            "warnings": [],
            "pruned": [],
            "chosen": list(names),
        },
    }


def _fresh_import(rec, **result_kw):
    """A run_import that asks the wizard's picker, as the real fresh path does."""

    def run_import(console, root, password, *, choose_releases=None, **_kw):
        rec.order.append("import")
        return _added(choose_releases(INDEX), **result_kw)

    return run_import


def test_an_unattended_install_takes_every_release_and_its_receipt_names_them():
    rec = Recorder(state=FRESH)
    deps = make_deps(rec)
    deps["run_import"] = _fresh_import(rec)
    con = recording()

    assert cli.main(["--yes"], console=con, deps=deps, input_fn=_never_asked) == 0

    text = con.export_text()
    receipt = text[text.index("Receipt") :]
    assert "brazil: added (follows the current release)" in receipt
    assert "australia: added (pinned)" in receipt
    assert "zurich: added (pinned)" in receipt
    assert "Version:" not in receipt


def test_an_interactive_install_picks_before_the_import():
    rec = Recorder(state=FRESH)
    deps = make_deps(rec)
    deps["run_import"] = _fresh_import(rec)
    con = recording()
    read = answers("p", "3", "", "", "", "", "", "", "")

    assert cli.main([], console=con, deps=deps, input_fn=read) == 0

    receipt = con.export_text().split("Receipt")[-1]
    assert "brazil: added" in receipt and "australia: added" in receipt
    assert "zurich" not in receipt


def test_a_release_that_failed_on_install_gets_its_card():
    rec = Recorder(state=FRESH)
    deps = make_deps(rec)
    card = errors.SetupError("EMB-41", "The download of zurich failed.", "Run it again.")
    deps["run_import"] = _fresh_import(rec, failed=("zurich",), card=card)
    con = recording()

    assert cli.main(["--yes"], console=con, deps=deps, input_fn=_never_asked) == 1  # R81

    text = con.export_text()
    assert "zurich: failed" in text
    assert "EMB-41" in text and "The download of zurich failed." in text


# --- updates ---


def _update_with(result, *, rec=None, code=0):
    rec = rec or Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["run_import"] = lambda *_a, **_k: result
    con = recording()
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == code
    return rec, con.export_text()


def test_an_update_lists_each_release_and_shows_a_failed_ones_card():
    result = _added(["brazil", "australia"])
    rows = result["releases"]["outcomes"]
    rows[0].update(outcome="updated", applied=2)
    card = errors.SetupError("EMB-41", "The download of australia failed.", "Run it again.")
    rows[1].update(outcome="failed", card=card, repeats=3)
    result["releases"]["warnings"] = ["The keyword search lane wasn't filled. (It said: 503)"]
    result["releases"]["pruned"] = ["Removed the backup migrate-x from 2026-11-01."]

    _rec, text = _update_with(result, code=1)  # a release failed (R76)

    receipt = text[text.index("Receipt") :]
    assert "brazil: applied 2 update(s) (follows the current release)" in receipt
    assert "australia: failed, the same way 3 runs in a row (pinned)" in receipt
    assert "The download of australia failed." in text and "EMB-41" in text
    assert "The keyword search lane wasn't filled. (It said: 503)" in receipt
    assert "Removed the backup migrate-x from 2026-11-01." in receipt


def test_an_updates_proposals_are_queued_for_a_person():
    result = _added(["brazil"])
    result["releases"]["proposals"] = [
        {"kind": "release-add", "release": "australia", "why": "Australia is available."}
    ]

    rec, _text = _update_with(result)

    released = [entry for entry in rec.proposed if entry[0].startswith("release-")]
    assert released == [("release-add", {"release": "australia"}, "Australia is available.")]


def test_a_proposal_that_cannot_be_queued_is_said_and_the_update_still_finishes():
    result = _added(["brazil"])
    result["releases"]["proposals"] = [
        {"kind": "release-drop", "release": "zurich", "why": "Zurich is retired."}
    ]
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["run_import"] = lambda *_a, **_k: result

    def refuse(kind, params, why):
        if kind.startswith("release-"):
            raise errors.SetupError("EMB-72", "That change doesn't fit this machine.", "Skip it.")

    deps["propose"] = refuse
    con = recording()
    assert cli.main([], console=con, deps=deps, input_fn=lambda: "u") == 0
    assert "Couldn't queue release-drop of zurich" in con.export_text()


# The feed's last day, relative to today, so each test keeps its meaning as the days pass.
TODAY = datetime.now(UTC).date()  # the day the receipt, the doctor and the tools go by
SOON = (TODAY + timedelta(days=90)).isoformat()
PAST = (TODAY - timedelta(days=90)).isoformat()


def retiring(day, verb="stops"):
    """The receipt's retirement line, as the doctor and the Claude tools word it too."""
    return (
        f"This install follows the single-release feed, which {verb} updating on {day}. "
        "Run `embeddington releases migrate` to move to per-release feeds."
    )


def _legacy(**extra):
    return {
        "mode": "diffs",
        "applied": 1,
        "cursor": "abc",
        "baseline": None,
        "adopted_from": None,
        **extra,
    }


def test_a_single_release_update_with_a_retirement_date_says_how_to_move():
    _rec, text = _update_with(_legacy(retires_on=SOON))
    assert retiring(SOON) in " ".join(text.split())


def test_after_its_last_day_the_receipt_says_the_feed_stopped():
    """#18: the same date test as the doctor's feed row and the tools' notice."""
    _rec, text = _update_with(_legacy(retires_on=PAST))
    assert retiring(PAST, "stopped") in " ".join(text.split())


def test_on_its_last_day_the_feed_has_stopped():
    """The doctor and the tools count the day itself as passed (``<=``); so does the receipt."""
    assert cli._feed_ended(TODAY.isoformat())
    assert not cli._feed_ended(SOON)
    assert not cli._feed_ended("not a date")


def test_the_retirement_line_needs_the_date():
    _rec, text = _update_with(_legacy(retires_on=None))
    assert "single-release feed" not in text
    _rec, text = _update_with(_legacy())
    assert "single-release feed" not in text


def test_a_release_install_never_shows_the_retirement_line():
    result = _added(["brazil"])
    result["retires_on"] = "2027-03-01"  # even if something put it there
    _rec, text = _update_with(result)
    assert "single-release feed" not in text


def test_a_repair_of_a_single_release_install_says_how_to_move_too():
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["run_import"] = lambda *_a, **_k: _legacy(retires_on=SOON)
    con = recording()
    assert cli.main([], console=con, deps=deps, input_fn=answers("r", "", "", "", "")) == 0
    text = " ".join(con.export_text().split())
    assert retiring(SOON) in text and "Version: abc" in text


def test_a_note_with_brackets_is_printed_as_it_was_said():
    result = _added(["brazil"])
    result["releases"]["warnings"] = ["The lane said [bold]nothing[/bold] and [x] stayed."]
    result["releases"]["pruned"] = ["Removed /state/[draft]/migrate-x."]
    _rec, text = _update_with(result)
    receipt = text[text.index("Receipt") :]
    assert "The lane said [bold]nothing[/bold] and [x] stayed." in receipt
    assert "Removed /state/[draft]/migrate-x." in receipt


def test_a_lone_release_is_named_not_counted():
    (brazil,) = [e for e in INDEX.releases if e.name == "brazil"]
    assert release_choice.all_label([brazil]) == ("Brazil: 628 MB download, about 2.5 GB on disk")
    assert release_choice.all_label(INDEX.releases).startswith("All three: ")


# --- R76: an update where a release failed exits nonzero ---


def _update_exit(result, argv=()):
    """Run an update with ``result`` as the import's; return (code, rec, smoke calls, text)."""
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["run_import"] = lambda *_a, **_k: result
    smoked = []
    deps["mcp_deps_installed"] = lambda: True
    deps["smoke_test_server"] = lambda: smoked.append(1) or ("ok", "")
    con = recording()
    code = cli.main(list(argv), console=con, deps=deps, input_fn=lambda: "u")
    return code, rec, smoked, con.export_text()


def _three(failed=()):
    card = errors.SetupError("EMB-41", "The download of australia failed.", "Run it again.")
    result = _added(["brazil", "australia", "zurich"], failed=failed, card=card)
    rows = result["releases"]["outcomes"]
    rows[0].update(outcome="updated", applied=2)
    if "australia" not in failed:
        rows[1].update(outcome="up-to-date")
    rows[2].update(outcome="up-to-date")
    return result


def test_an_update_whose_releases_all_worked_or_were_current_exits_0():
    code, _rec, _smoked, _text = _update_exit(_three())
    assert code == 0


@pytest.mark.parametrize("argv", [(), ("--update",)])
def test_an_update_where_one_release_failed_exits_1_after_every_step(argv):
    code, rec, smoked, text = _update_exit(_three(failed=("australia",)), argv)

    assert code == 1  # the code main returns for a failed update
    assert "claude_wiring" in rec.order and smoked == [1]  # Claude wiring and the smoke check ran
    receipt = text[text.index("Receipt") :]
    assert "brazil: applied 2 update(s) (follows the current release)" in receipt
    assert "australia: failed" in receipt
    assert "zurich: already current (pinned)" in receipt
    assert "The download of australia failed." in receipt  # its card, after the receipt


# --- R81: every failed release is journaled once and on every receipt ---


def real_import(stack, root, *, interrupt=None):
    """The real ``run_import`` on ``stack``'s fakes, called the way the wizard calls it.

    Its cards are the real ones (named, with the add command on a fresh install); nothing
    reaches a store, a feed or the network. ``interrupt`` names a release whose fetch is
    interrupted (KeyboardInterrupt), as a Ctrl-C or a timeout would.
    """
    from installer import import_step
    from tests.installer.engine.test_release_changes import wiring
    from tests.releases import fixtures as fx

    def release_wiring():
        w = wiring(stack)
        if interrupt is None:
            return w

        def client_for(entry):
            if entry.name == interrupt:
                raise KeyboardInterrupt
            return w.client_for(entry)

        return dataclasses.replace(w, client_for=client_for)

    repo = root / "import-clone"  # not the context's clone: the plan must still see none
    (repo / "consumer").mkdir(parents=True, exist_ok=True)
    (repo / "mcp").mkdir(exist_ok=True)
    (repo / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={fx.CANARY}\n")

    def run_import(console, _root, password, **kw):
        return import_step.run_import(
            console,
            repo,
            password,
            env={"EMBEDDINGTON_HOME": str(stack.state_dir)},
            home=root,
            cwd=root,
            update_fn=_never_asked,
            wiring_fn=lambda *_a: ("rc", stack.qdrant, stack.arango, "importer"),
            release_wiring_fn=release_wiring,
            now=lambda: fx.NOW,
            **kw,
        )

    return run_import


def journal():
    """The errors journal's entries, newest first (the state dir is a tmp_path)."""
    from installer.engine import cards

    return cards.recent_cards(cli._state_dir(), limit=cards.KEEP)


def test_an_install_holding_one_release_and_failing_the_other_says_so_and_exits_1(tmp_path):
    from tests.installer.engine.test_release_changes import sized_stack

    stack = sized_stack(tmp_path / "stack")
    del stack.feeds["b"]  # b's download fails; a is added
    rec = Recorder(state=FRESH)
    deps = make_deps(rec)
    deps["run_import"] = real_import(stack, tmp_path)
    con = recording()

    code = cli.main([], console=con, deps=deps, input_fn=lambda: "")  # Enter: every release

    text = con.export_text()
    receipt = text[text.index("Receipt") :]
    assert "a: added (follows the current release)" in receipt
    assert "b: failed" in receipt
    assert "b wasn't added:" in receipt  # its card, after the receipt
    assert "embeddington releases add b" in receipt  # whose fix is the add command
    (entry,) = journal()  # journaled once
    assert entry["code"] == "EMB-41" and entry["summary"].startswith("b wasn't added:")
    assert entry["fix_command"] == "embeddington releases add b"
    assert entry["flow"] == "install"
    assert code == 1  # R76: a finished run with a failed release exits 1


def test_a_repair_where_a_release_failed_journals_it_as_a_repair_and_exits_1():
    stack_card = errors.SetupError("EMB-41", "The update of zurich failed: no route.", "Again.")
    deps = make_deps(Recorder(state=ALL_GOOD))
    result = _added(["brazil", "zurich"], failed=("zurich",), card=stack_card)
    deps["run_import"] = lambda *_a, **_k: result
    con = recording()

    code = cli.main(["--repair", "--yes"], console=con, deps=deps, input_fn=_never_asked)

    assert "The update of zurich failed: no route." in con.export_text()
    (entry,) = journal()
    assert (entry["code"], entry["flow"]) == ("EMB-41", "repair")
    assert code == 1


# --- R83: a run stopped by a later error still shows the release cards it gathered ---


def _stop(code="EMB-44"):
    def stopped(*_a, **_k):
        raise errors.SetupError(code, "A later step failed.", "Fix the later step.")

    return stopped


ZURICH_CARD = errors.SetupError("EMB-41", "zurich wasn't added: no route.", "Add it again.")


def test_an_install_stopped_after_a_release_failed_still_shows_and_journals_its_card():
    rec = Recorder(state=FRESH)
    deps = make_deps(rec)
    deps["run_import"] = _fresh_import(rec, failed=("zurich",), card=ZURICH_CARD)
    deps["claude_wiring"] = _stop()
    con = recording()

    assert cli.main(["--yes"], console=con, deps=deps, input_fn=_never_asked) == 1

    text = con.export_text()
    assert text.count("zurich wasn't added: no route.") == 1
    assert text.index("zurich wasn't added") < text.index("A later step failed.")
    assert [e["code"] for e in journal()] == ["EMB-44", "EMB-41"]  # each once


def test_an_update_whose_stores_never_settled_still_shows_the_last_imports_release_card(
    monkeypatch,
):
    """The import ran twice (EMB-44 retry); only the second run's card is this run's."""
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["run_import"] = lambda *_a, **_k: _added(["zurich"], failed=("zurich",), card=ZURICH_CARD)
    deps["proof_of_life"] = _stop("EMB-44")
    con = recording()

    assert cli.main(["--update", "--yes"], console=con, deps=deps, input_fn=_never_asked) == 1

    assert con.export_text().count("zurich wasn't added: no route.") == 1
    assert [e["code"] for e in journal()] == ["EMB-44", "EMB-41"]


def test_an_update_stopped_by_a_later_step_still_shows_the_release_card():
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["run_import"] = lambda *_a, **_k: _added(["zurich"], failed=("zurich",), card=ZURICH_CARD)
    deps["ensure_claude_wiring"] = _stop("EMB-31")
    con = recording()

    assert cli.main(["--update", "--yes"], console=con, deps=deps, input_fn=_never_asked) == 1

    assert con.export_text().count("zurich wasn't added: no route.") == 1
    assert [e["code"] for e in journal()] == ["EMB-31", "EMB-41"]


def test_a_fresh_install_where_every_add_failed_shows_every_releases_card(tmp_path):
    from tests.installer.engine.test_release_changes import sized_stack

    stack = sized_stack(tmp_path / "stack")
    del stack.feeds["a"], stack.feeds["b"]  # neither download works
    deps = make_deps(Recorder(state=FRESH))
    deps["run_import"] = real_import(stack, tmp_path)
    con = recording()

    assert cli.main(["--yes"], console=con, deps=deps, input_fn=_never_asked) == 1

    text = con.export_text()
    assert "a wasn't added:" in text and "b wasn't added:" in text
    assert sorted(e["summary"][:15] for e in journal()) == ["a wasn't added:", "b wasn't added:"]


def test_a_stop_after_the_receipt_does_not_show_a_release_card_twice():
    rec = Recorder(state=ALL_GOOD)
    deps = make_deps(rec)
    deps["run_import"] = lambda *_a, **_k: _added(["zurich"], failed=("zurich",), card=ZURICH_CARD)
    deps["waiting"] = _stop("EMB-31")  # after the receipt and its cards
    con = recording()

    assert cli.main(["--update", "--yes"], console=con, deps=deps, input_fn=_never_asked) == 1

    assert con.export_text().count("zurich wasn't added: no route.") == 1


# --- R84: an install killed after its first add is finished by the next run ---


@pytest.mark.parametrize(
    "argv, typed", [(["--update", "--yes"], None), ([], "u")], ids=["update", "menu"]
)
def test_an_install_killed_after_its_first_add_is_finished_by_the_next_run(tmp_path, argv, typed):
    from tests.installer.engine.test_release_changes import sized_stack

    stack = sized_stack(tmp_path / "stack")
    deps = make_deps(Recorder(state=FRESH))
    deps["run_import"] = real_import(stack, tmp_path, interrupt="b")
    with pytest.raises(KeyboardInterrupt):
        cli.main(["--yes"], console=recording(), deps=deps, input_fn=_never_asked)

    rec = Recorder(state=ALL_GOOD)  # the state file is there now: it reads as installed
    deps = make_deps(rec)
    deps["run_import"] = real_import(stack, tmp_path)
    con = recording()
    typing = answers(typed) if typed else _never_asked
    code = cli.main(argv, console=con, deps=deps, input_fn=typing)

    text = con.export_text()
    assert "b: added (pinned)" in text[text.index("Receipt") :]
    assert [p for p in rec.proposed if p[1].get("release") == "b"] == []
    assert code == 0


# --- R87: an HTTP protocol error reading the index degrades like any unreadable index ---


def broken_http(exc):
    def http_get(_url, timeout=None):
        raise exc

    return http_get


PROTOCOL_ERRORS = [
    http.client.IncompleteRead(b"{", 100),
    http.client.BadStatusLine("garbage"),
    http.client.RemoteDisconnected("closed"),
]


@pytest.mark.parametrize("exc", PROTOCOL_ERRORS, ids=lambda e: type(e).__name__)
def test_an_index_that_breaks_off_mid_answer_is_an_oserror(exc):
    with pytest.raises(OSError):
        release_choice.read_offered(broken_http(exc))
