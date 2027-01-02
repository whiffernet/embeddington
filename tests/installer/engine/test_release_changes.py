"""The release Change kinds: their cards, previews, ``is_done`` and the wiring tests share.

Every store is a fake (``tests.releases.fixtures.Stack``) and every feed a ``FakeFetcher``; the
production wiring (``release_changes.connect``) is replaced by `wiring`, so nothing here reaches
a network, a container runtime or a real store.
"""

import copy
import dataclasses
import errno
import inspect
import json
import ssl
import urllib.error
from types import SimpleNamespace

import pytest

from consumer import restore_ops
from consumer.releases import errors as rel_errors
from consumer.releases import state as state_mod
from consumer.releases.index import feed_client, human_size, parse_index
from consumer.writers import StoreWriteError
from embeddington.errors import (
    ChainGapError,
    ChecksumError,
    EmbeddingtonError,
    ManifestError,
    RecordError,
    SchemaVersionError,
)
from installer import errors as setup_errors
from installer import release_import, windows_side
from installer.engine import changes, pending, release_cards, release_changes
from installer.engine.levels import Level
from installer.errors import SetupError
from tests.installer.test_windows_side import small_drive
from tests.installer.test_windows_task import ENV
from tests.releases import fixtures as fx
from tests.releases.test_migrate import MigrateFakes, legacy_stack

KINDS = (
    "release-add",
    "release-drop",
    "release-readd",
    "release-migrate",
    "release-migrate-undo",
    "release-cancel-add",
)
A_DOWNLOAD, A_DISK = 628_000_000, 2_500_000_000
B_DOWNLOAD, B_DISK = 609_000_000, 2_400_000_000


# --- shared rig (test_release_verbs imports these) ---


def sized_index(*, drop=()):
    """The fixture index with real-looking sizes, so every size shows as a distinct number.

    ``drop`` names releases the index no longer offers.
    """
    doc = copy.deepcopy(fx.INDEX_DOC)
    sizes = {"a": (A_DOWNLOAD, A_DISK), "b": (B_DOWNLOAD, B_DISK)}
    for entry in doc["releases"]:
        entry["baseline_size_bytes"], entry["disk_estimate_bytes"] = sizes[entry["name"]]
    doc["releases"] = [e for e in doc["releases"] if e["name"] not in drop]
    return parse_index(doc)


def sized_stack(root, *held):
    """A Stack whose index has `sized_index` sizes, holding ``held`` (the first follows)."""
    stack = fx.Stack(root)
    stack.index = sized_index()
    for n, name in enumerate(held):
        stack.add(name, mode="follow-current" if n == 0 else "pinned")
    return stack


def sized_legacy(root):
    """A single-release install (``legacy_stack``) with the sized index, plus its fakes."""
    stack = legacy_stack(root)
    stack.index = sized_index()
    return stack, MigrateFakes(stack)


def wiring(stack, fakes=None):
    """What ``release_changes.connect`` returns, built on ``stack``'s fakes."""
    return release_changes.Wiring(
        index=stack.index,
        endpoints=fx.ENDPOINTS,
        qdrant=fakes.qdrant if fakes is not None else stack.qdrant,
        arango=stack.arango,
        client_for=lambda entry: feed_client(stack.fetcher(), fx.REPO, entry),
        work_dir=stack.work_dir,
        add_ops=stack.recorder.ops(),
        migrate_ops=fakes.ops() if fakes is not None else None,
    )


def use(monkeypatch, stack, fakes=None):
    """Point ``release_changes.connect`` at ``stack``; return the list of contexts it saw."""
    seen = []

    def connect(ctx):
        seen.append(ctx)
        return wiring(stack, fakes)

    monkeypatch.setattr(release_changes, "connect", connect)
    return seen


def text_of(preview):
    """Every line of a Preview, as one string."""
    d = preview.to_dict()
    return "\n".join(
        [d["title"], *d["before"], *d["after"], *d["steps"], str(d["backup"]), d["undo"]]
    )


# --- the error cards (R66, R69, R70) ---


def _engine_error_factories():
    """One instance of every error class consumer/releases/errors.py defines."""
    return {
        rel_errors.ReleaseNotOffered: lambda: rel_errors.ReleaseNotOffered("zz"),
        rel_errors.ReleaseEmptied: lambda: rel_errors.ReleaseEmptied("b", offered=True),
        rel_errors.StoreNotReady: lambda: rel_errors.StoreNotReady(ConnectionError("refused")),
        rel_errors.ReleaseNotHeld: lambda: rel_errors.ReleaseNotHeld("b"),
        rel_errors.LastReleaseRefused: lambda: rel_errors.LastReleaseRefused("a"),
        rel_errors.ReleaseCheckFailed: lambda: rel_errors.ReleaseCheckFailed(
            "b", "3 staged entities belong to another release"
        ),
        rel_errors.ReleaseStateError: lambda: rel_errors.ReleaseStateError(
            "release state at /s/releases/state.json is unreadable: Expecting value"
        ),
        rel_errors.NotEnoughDisk: lambda: rel_errors.NotEnoughDisk(5_000_000_000, 1_200_000_000),
        rel_errors.DiskFull: lambda: rel_errors.DiskFull("the drop's journal", "/s/backups"),
        rel_errors.LegacyInstall: rel_errors.LegacyInstall,
        rel_errors.UnfinishedAdd: lambda: rel_errors.UnfinishedAdd("b"),
        rel_errors.InstallBusy: rel_errors.InstallBusy,
        rel_errors.MigrateRefused: lambda: rel_errors.MigrateRefused("it already holds releases"),
        rel_errors.BackupCheckFailed: lambda: rel_errors.BackupCheckFailed(
            "entities_v3 holds 3 documents but the dump has 2"
        ),
        rel_errors.MigrateIncomplete: lambda: rel_errors.MigrateIncomplete("b", ["a"]),
        rel_errors.UndoRefused: lambda: rel_errors.UndoRefused("its backup migrate-x is gone"),
        rel_errors.UndoIncomplete: lambda: rel_errors.UndoIncomplete(
            "migrate-x", "it stopped on OSError"
        ),
        rel_errors.MigrateUnfinished: rel_errors.MigrateUnfinished,
        rel_errors.UndoUnfinished: rel_errors.UndoUnfinished,
        rel_errors.MigratedInstall: rel_errors.MigratedInstall,
    }


def _engine_error_classes():
    return {
        cls
        for _name, cls in inspect.getmembers(rel_errors, inspect.isclass)
        if cls.__module__ == rel_errors.__name__ and issubclass(cls, Exception)
    }


def test_the_factories_cover_every_engine_error_class():
    """Not vacuous: a class added to errors.py without a card fails here first."""
    assert set(_engine_error_factories()) == _engine_error_classes()


@pytest.mark.parametrize(
    "cls", sorted(_engine_error_factories(), key=lambda c: c.__name__), ids=lambda c: c.__name__
)
def test_every_engine_error_reaches_its_own_card_never_emb99(cls):
    err = release_cards.release_error(_engine_error_factories()[cls]())
    assert isinstance(err, SetupError)
    assert err.code != "EMB-99"
    assert err.code in setup_errors.CODES
    assert err.friendly and err.fix


@pytest.mark.parametrize(
    ("exc", "code", "words"),
    [
        (rel_errors.ReleaseNotOffered("zz"), "EMB-46", ["zz", "embeddington releases list"]),
        (rel_errors.ReleaseNotHeld("b"), "EMB-46", ["doesn't hold", "'b'"]),
        (rel_errors.LastReleaseRefused("a"), "EMB-47", ["only release", "'a'"]),
        (
            rel_errors.ReleaseCheckFailed("b", "3 staged entities belong to another release"),
            "EMB-48",
            ["3 staged entities belong to another release"],
        ),
        (rel_errors.LegacyInstall(), "EMB-49", ["embeddington releases migrate"]),
        (rel_errors.NotEnoughDisk(5_000_000_000, 1_200_000_000), "EMB-91", ["5.0 GB", "1.2 GB"]),
        (rel_errors.InstallBusy(), "EMB-94", ["Another embeddington change"]),
        (rel_errors.MigrateRefused("it already holds releases"), "EMB-95", ["already holds"]),
        (rel_errors.UndoRefused("its backup migrate-x is gone"), "EMB-95", ["migrate-x is gone"]),
        (rel_errors.BackupCheckFailed("the dump has 2"), "EMB-95", ["the dump has 2"]),
        (rel_errors.UnfinishedAdd("b"), "EMB-96", ["embeddington releases add b"]),
        (rel_errors.MigrateIncomplete("b", ["a"]), "EMB-96", ["embeddington releases migrate"]),
        (rel_errors.MigrateIncomplete(None, []), "EMB-96", ["embeddington releases migrate"]),
        (
            rel_errors.UndoIncomplete("migrate-x", "it stopped on OSError"),
            "EMB-96",
            ["migrate-x", "embeddington releases migrate --undo"],
        ),
        (rel_errors.MigratedInstall(), "EMB-97", ["embeddington update"]),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else str(v)[:12],
)
def test_each_card_gives_its_own_advice(exc, code, words):
    err = release_cards.release_error(exc)
    assert err.code == code
    text = f"{err.friendly} {err.fix}"
    for word in words:
        assert word in text


@pytest.mark.parametrize(
    "words",
    [
        "On a one-release install, add another release first",
        "A release the feed no longer offers can't be added again, so don't drop it",
    ],
    ids=["one-release-install", "release-no-longer-offered"],
)
def test_the_force_baseline_card_names_where_drop_and_add_again_cant_work(words):
    """NB3: EMB-97's "drop it and add it again" is refused on a one-release install (EMB-47)
    and, for a release the feed no longer offers, drops its only copy."""
    card = release_cards.force_baseline_refused()
    assert card.code == "EMB-97"
    assert words in " ".join(card.fix.split())


def test_a_disk_that_fills_while_a_journal_is_written_gets_the_disk_card(tmp_path):
    """Minor 2: a full disk is foreseeable, so it is EMB-91 with a fix, never EMB-99."""
    err = release_cards.release_error(rel_errors.DiskFull("the drop's journal", tmp_path / "bk"))
    assert err.code == "EMB-91" and err.rerun
    assert "the drop's journal" in err.friendly and "Nothing was changed" in err.friendly
    assert f"Free some space on the disk that holds {tmp_path / 'bk'}" in err.fix
    assert "run the same command again" in err.fix


def test_a_download_the_networks_certificate_stops_says_so():
    """#222: "check your internet connection" can't help on a network that re-signs HTTPS."""
    refused = ssl.SSLCertVerificationError(1, "certificate verify failed")
    err = release_cards.release_error(urllib.error.URLError(refused))
    assert err.code == "EMB-41" and err.rerun
    assert "certificate" in err.friendly and "another network" in err.fix
    plain = release_cards.release_error(urllib.error.URLError("name resolution failed"))
    assert "certificate" not in f"{plain.friendly} {plain.fix}"


def test_not_enough_disk_names_both_numbers_and_the_work_folder(tmp_path):
    err = release_cards.release_error(
        rel_errors.NotEnoughDisk(5_000_000_000, 1_200_000_000), work_dir=tmp_path / "work"
    )
    assert "5.0 GB" in err.friendly and "1.2 GB" in err.friendly
    assert str(tmp_path / "work") in err.fix


def _qdrant_refused():
    """A store client's own error, as Qdrant's UnexpectedResponse reaches the card."""
    cls = type("UnexpectedResponse", (Exception,), {"__module__": "qdrant_client.http.exceptions"})
    return cls("500")


def _free(monkeypatch, free):
    monkeypatch.setattr(
        windows_side.shutil, "disk_usage", lambda _p: SimpleNamespace(free=free, total=0, used=0)
    )


@pytest.mark.parametrize(
    "exc",
    [_qdrant_refused(), StoreWriteError("no"), OSError(errno.EIO, "Input/output error")],
    ids=["qdrant", "store-write", "io-error"],
)
def test_a_store_failure_on_a_full_disk_says_the_disk_filled_up(monkeypatch, tmp_path, exc):
    """#224: a Mac's full disk reached people as "Something unexpected went wrong"."""
    _free(monkeypatch, 3_000_000_000)
    err = release_cards.release_error(exc, work_dir=tmp_path)
    assert err.code == "EMB-91" and err.rerun
    assert "3.0 GB of disk is free" in err.friendly and "most likely filled up" in err.friendly
    assert type(exc).__name__ in err.friendly
    assert "Nothing was changed" not in err.friendly  # part of the release may be in
    assert str(tmp_path) in err.fix

    _free(monkeypatch, 50_000_000_000)  # with room left, the disk isn't blamed
    assert release_cards.release_error(exc, work_dir=tmp_path).code in {"EMB-45", "EMB-99"}


def test_no_space_left_is_a_full_disk_whatever_is_free_afterwards(monkeypatch, tmp_path):
    """The failed add removes its downloads, so there can be room again by now."""
    _free(monkeypatch, 50_000_000_000)
    err = release_cards.release_error(OSError(errno.ENOSPC, "No space left"), work_dir=tmp_path)
    assert err.code == "EMB-91" and "filled up" in err.friendly


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (KeyError("x"), "EMB-99"),  # our own bug
        (FileNotFoundError(2, "gone"), "EMB-99"),
        (json.JSONDecodeError("bad", "{", 0), "EMB-99"),
        (RecordError("bad record"), "EMB-45"),
        (ConnectionError("no network"), "EMB-41"),
        (rel_errors.InstallBusy(), "EMB-94"),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else v,
)
def test_an_almost_full_disk_is_not_blamed_for_other_errors(monkeypatch, tmp_path, exc, code):
    _free(monkeypatch, 1_000_000_000)
    assert release_cards.release_error(exc, work_dir=tmp_path).code == code


def test_a_disk_that_cannot_be_measured_or_named_leaves_the_error_as_it_was(monkeypatch, tmp_path):
    assert release_cards.release_error(_qdrant_refused()).code == "EMB-99"  # no folder known

    def broken(_path):
        raise OSError("gone")

    monkeypatch.setattr(windows_side.shutil, "disk_usage", broken)
    assert release_cards.release_error(_qdrant_refused(), work_dir=tmp_path).code == "EMB-99"


def test_a_damaged_state_file_is_never_blamed_on_the_feed():
    """R53: ReleaseStateError is a ManifestError, but its card is about the state file."""
    err = release_cards.release_error(_engine_error_factories()[rel_errors.ReleaseStateError]())
    assert err.code == "EMB-92"
    assert "your release state file is damaged" in err.friendly.lower()
    assert "feed" not in f"{err.friendly} {err.fix}".lower()


def test_an_unfinished_undo_is_told_to_run_the_undo_not_the_migrate():
    """UndoUnfinished subclasses MigrateUnfinished: it must be matched first."""
    undo = release_cards.release_error(rel_errors.UndoUnfinished())
    migrate = release_cards.release_error(rel_errors.MigrateUnfinished())
    assert undo.code == migrate.code == "EMB-96"
    assert undo.fix_command == "embeddington releases migrate --undo"
    assert "undo" in undo.friendly.lower()


@pytest.mark.parametrize(
    "exc", [rel_errors.MigrateUnfinished(), rel_errors.MigrateIncomplete("b", ["a"])]
)
def test_a_migrate_card_without_its_choice_names_no_command_that_might_add_more(exc):
    """Important 1: plain `releases migrate` adds every offered release; the card can't know
    the --releases the migrate began with, so it says to run that same command instead."""
    err = release_cards.release_error(exc)
    assert err.fix_command is None
    assert "same embeddington releases migrate" in err.fix and "--releases" in err.fix


def test_a_migrate_card_with_its_choice_names_the_exact_command():
    err = release_cards.for_migrate(
        release_cards.release_error(rel_errors.MigrateIncomplete("b", [])), "b"
    )
    assert err.fix_command == "embeddington releases migrate --releases b"
    assert "embeddington releases migrate --releases b" in err.fix
    assert "embeddington releases migrate --undo" in err.fix  # the way back is unchanged
    every = release_cards.for_migrate(
        release_cards.release_error(rel_errors.MigrateUnfinished()), "all"
    )
    assert every.fix_command == "embeddington releases migrate"
    undo = release_cards.for_migrate(release_cards.release_error(rel_errors.UndoUnfinished()), "b")
    assert undo.fix_command == "embeddington releases migrate --undo"


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (ChecksumError("asset b.zst does not match its sha256"), "EMB-42"),
        (restore_ops.SnapshotChecksumError("technology"), "EMB-42"),
        (urllib.error.URLError("name resolution failed"), "EMB-41"),
        (urllib.error.HTTPError("https://x/y", 503, "unavailable", {}, None), "EMB-41"),
        (TimeoutError("timed out"), "EMB-41"),
        (ConnectionResetError("reset"), "EMB-41"),
        (ManifestError("feed manifest is not valid"), "EMB-45"),
        (SchemaVersionError("feed has schema major 4"), "EMB-45"),
        (ChainGapError("diff does not continue the chain"), "EMB-45"),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else v,
)
def test_download_checksum_and_feed_errors_keep_their_codes(exc, code):
    assert release_cards.release_error(exc).code == code


# Named like the store clients' own errors: httpx's (Qdrant's transport) and requests' (Arango's).
_HttpxHTTPError = type("HTTPError", (Exception,), {})
_HttpxConnectError = type("ConnectError", (_HttpxHTTPError,), {})
_RequestsConnectionError = type("ConnectionError", (OSError,), {})


@pytest.mark.parametrize(
    "exc",
    [_HttpxConnectError("refused"), _RequestsConnectionError("refused")],
    ids=["httpx", "requests"],
)
def test_a_store_client_error_named_like_a_download_error_is_not_emb41(exc, capsys):
    """A store that is down is not a failed feed download, whatever its client calls it."""
    err = release_cards.release_error(exc)
    assert err.code == "EMB-99" and type(exc).__name__ in err.friendly
    capsys.readouterr()


def test_anything_else_is_emb99_naming_only_the_class(capsys):
    err = release_cards.release_error(RuntimeError(f"kaboom {fx.CANARY}"))
    assert err.code == "EMB-99"
    assert "RuntimeError" in err.friendly
    assert fx.CANARY not in f"{err.friendly} {err.fix}"
    capsys.readouterr()  # the traceback went to stderr


def test_a_setup_error_passes_through_unchanged():
    original = SetupError("EMB-33", "no password", "re-run the installer")
    assert release_cards.release_error(original) is original


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("URLError", "EMB-41"),
        ("HTTPError", "EMB-41"),
        ("TimeoutError", "EMB-41"),
        ("timeout", "EMB-41"),  # socket.timeout's old name
        ("ConnectionResetError", "EMB-41"),
        ("ChecksumError", "EMB-42"),
        ("SnapshotChecksumError", "EMB-42"),
        ("ReleaseCheckFailed", "EMB-48"),
        ("KeyError", "EMB-99"),
        ("StoreWriteError", "EMB-45"),
        ("ChainGapError", "EMB-45"),
        ("ManifestError", "EMB-45"),
    ],
)
def test_an_update_outcome_maps_its_error_class_to_a_code(name, code):
    """R31: download and HTTP errors are EMB-41, checksums EMB-42, the rest by class or 99."""
    assert release_cards.outcome_code(name) == code


# --- R71: one table, advice that fits a release change ---


def _feed_and_store_errors():
    from consumer.writers import StoreWriteError

    return {
        "ChainGapError": lambda: ChainGapError("diff 7 does not continue the chain"),
        "ManifestError": lambda: ManifestError("feed manifest is not valid"),
        "SchemaVersionError": lambda: SchemaVersionError("feed has schema major 9"),
        "StoreWriteError": lambda: StoreWriteError("qdrant refused the upsert"),
        "ChecksumError": lambda: ChecksumError("b.zst does not match"),
        "SnapshotChecksumError": lambda: restore_ops.SnapshotChecksumError("technology"),
        "URLError": lambda: urllib.error.URLError("name resolution failed"),
        "HTTPError": lambda: urllib.error.HTTPError("https://x/y", 503, "unavailable", {}, None),
        "TimeoutError": lambda: TimeoutError("timed out"),
        "ConnectionResetError": lambda: ConnectionResetError("reset"),
        "KeyError": lambda: KeyError("x"),
    }


_AGREEMENT = {
    **{cls.__name__: make for cls, make in _engine_error_factories().items()},
    **_feed_and_store_errors(),
}


@pytest.mark.parametrize("name", sorted(_AGREEMENT))
def test_the_live_card_and_the_recorded_outcome_get_the_same_code(name, capsys):
    """R71: `releases list` shows a recorded failure with the code its live card has."""
    exc = _AGREEMENT[name]()
    assert release_cards.outcome_code(type(exc).__name__) == release_cards.release_error(exc).code
    capsys.readouterr()


def _every_embeddington_error():
    """Every EmbeddingtonError class in the consumer and the format, by module and name."""
    import importlib
    import pkgutil

    import consumer
    from embeddington import errors as emb

    modules = [emb] + [
        importlib.import_module(info.name)
        for info in pkgutil.walk_packages(consumer.__path__, "consumer.")
    ]
    found = {}
    for module in modules:
        for cls in vars(module).values():
            if (
                isinstance(cls, type)
                and issubclass(cls, emb.EmbeddingtonError)
                and cls.__module__ == module.__name__
            ):
                found[f"{module.__name__}.{cls.__name__}"] = cls
    return found


_EVERY_ERROR = _every_embeddington_error()


@pytest.mark.parametrize("qualname", sorted(_EVERY_ERROR))
def test_every_engine_error_class_shows_one_code_live_and_recorded(qualname, capsys):
    """R71 guard: a new error class (one subclassing a feed error in a module too heavy for
    release_cards to import, say) can't show one code live and another in `releases list`."""
    cls = _EVERY_ERROR[qualname]
    make = _engine_error_factories().get(cls)
    exc = make() if make else cls("CANARY-detail")
    assert release_cards.outcome_code(cls.__name__) == release_cards.release_error(exc).code
    capsys.readouterr()


def test_the_error_walk_finds_the_heavy_modules_errors():
    """The guard above is not vacuous: it reaches the store writer's and restore_ops' errors."""
    names = {q.rsplit(".", 1)[1] for q in _EVERY_ERROR}
    assert {"StoreWriteError", "SnapshotError", "LexicalIndexError", "UnfinishedAdd"} <= names
    assert len(_EVERY_ERROR) >= 29  # as of this change


@pytest.mark.parametrize("name", ["ChainGapError", "ManifestError", "StoreWriteError"])
def test_feed_and_store_errors_get_advice_that_fits_a_release_change(name):
    """R71: never EMB-45's single-release advice (re-run the installer, embeddington-consume)."""
    err = release_cards.release_error(_feed_and_store_errors()[name]())
    assert err.code == "EMB-45"
    text = f"{err.friendly} {err.fix}"
    assert "installer" not in text and "embeddington-consume" not in text
    assert "Run the same command again" in err.fix


def test_the_emb45_troubleshooting_entry_covers_release_commands():
    from pathlib import Path

    doc = (Path(__file__).parents[3] / "docs" / "troubleshooting.md").read_text()
    section = doc.split("### EMB-45", 1)[1].split("\n### ", 1)[0]
    assert "embeddington releases" in section


def test_stale_defaults_round_trip(tmp_path):
    """False right after a real publish; True after a save that publishes nothing."""
    stack = sized_stack(tmp_path, "a", "b")
    current = state_mod.load(stack.state_dir)
    state_mod.publish_search_defaults(stack.state_dir, current, stack.index)
    assert release_cards.stale_defaults(stack.state_dir, stack.index) is False
    current.default_release = "b"
    state_mod.save(stack.state_dir, current)
    assert release_cards.stale_defaults(stack.state_dir, stack.index) is True
    state_mod.publish_search_defaults(stack.state_dir, current, stack.index)
    assert release_cards.stale_defaults(stack.state_dir, stack.index) is False
    current.default_release = "current"
    del current.held["b"]
    state_mod.save(stack.state_dir, current)  # as a drop whose publish failed leaves it
    assert release_cards.stale_defaults(stack.state_dir, stack.index) is True


def test_a_failure_after_a_finished_change_with_current_defaults_says_it_finished(tmp_path):
    """failure_card's other branch: in place, defaults current, so not EMB-93."""
    stack = sized_stack(tmp_path, "a", "b")
    w = SimpleNamespace(index=stack.index, work_dir=stack.work_dir)
    ctx = SimpleNamespace(state_dir=lambda: stack.state_dir)
    err = release_cards.failure_card(
        ctx, w, rel_errors.ReleaseCheckFailed("b", "x"), what="the add of b", in_place=lambda: True
    )
    assert err.code == "EMB-48"
    assert err.friendly.startswith("The add of b itself finished, but a step after it failed.")


def test_the_card_mapping_lives_in_release_cards():
    """R74: Task 10's update receipt imports the mapping from its own module."""
    for fn in (
        release_cards.release_error,
        release_cards.outcome_code,
        release_cards.failure_card,
        release_cards.stale_defaults,
    ):
        assert fn.__module__ == "installer.engine.release_cards", fn


# --- R73: journals of this release only ---


def test_journals_of_never_matches_a_release_whose_name_starts_with_this_ones(tmp_path):
    ours = [
        "drop-au-2026-12-05T12-00-00+00-00.jsonl.zst",
        "drop-au-2026-12-05T12-00-00+00-00-2-rolled-back.jsonl.zst",
    ]
    theirs = [
        "drop-au-2027-2026-12-05T12-00-00+00-00.jsonl.zst",  # release au-2027
        "drop-au-2026-12-2026-12-05T12-00-00+00-00.jsonl.zst",  # release au-2026-12
    ]
    for name in ours + theirs:
        (tmp_path / name).write_bytes(b"x")
    assert [p.name for p in release_changes.journals_of(tmp_path, "au")] == sorted(ours)
    assert [p.name for p in release_changes.journals_of(tmp_path, "au-2027")] == [theirs[0]]


def test_every_new_code_is_registered():
    for code in ("EMB-46", "EMB-47", "EMB-48", "EMB-49", *(f"EMB-9{n}" for n in range(1, 8))):
        assert code in setup_errors.CODES, code
    assert "EMB-98" not in setup_errors.CODES  # test_errors uses it as the unregistered one


# --- registration ---


def test_importing_pending_registers_every_release_kind_as_preview_first():
    assert pending.REGISTRY is changes.REGISTRY
    for kind in KINDS:
        assert kind in changes.REGISTRY, kind
        assert changes.REGISTRY[kind].level is Level.PREVIEW_FIRST


# --- previews ---


def test_the_add_preview_shows_download_disk_and_time(ctx_factory, tmp_path, monkeypatch):
    stack = sized_stack(tmp_path, "a")
    use(monkeypatch, stack)
    preview = changes.REGISTRY["release-add"].preview(ctx_factory(), {"release": "b"})
    text = text_of(preview)
    assert human_size(B_DOWNLOAD) in text  # "609 MB"
    assert human_size(B_DISK) in text  # "2.4 GB"
    seconds = B_DOWNLOAD / release_changes.BYTES_PER_SECOND
    assert release_changes.BYTES_PER_SECOND == 2_000_000  # measured on real data
    assert seconds > 60 and "about 5 minutes" in text
    assert "embeddington releases drop b" in preview.undo
    assert fx.CANARY not in json.dumps(preview.to_dict())


@pytest.mark.parametrize("kind", ["release-add", "release-readd"])
def test_the_add_previews_time_is_for_the_whole_add_never_a_link_speed(
    ctx_factory, tmp_path, monkeypatch, kind
):
    """I7: BYTES_PER_SECOND is a whole add's rate (download, staging, merge, indexes), so
    "at 2 MB/s" read as a network speed; the preview says what the minutes cover."""
    stack = sized_stack(tmp_path, "a")
    use(monkeypatch, stack)
    text = text_of(changes.REGISTRY[kind].preview(ctx_factory(), {"release": "b"}))
    assert "609 MB to download, about 5 minutes in all (longer if slow)" in (text)
    assert "B/s" not in text  # no rate in MB/s, which read as a link speed


def test_the_migrate_previews_time_covers_every_add(ctx_factory, tmp_path, monkeypatch):
    stack, fakes = sized_legacy(tmp_path)
    use(monkeypatch, stack, fakes)
    text = text_of(changes.REGISTRY["release-migrate"].preview(ctx_factory(), {"releases": "all"}))
    assert "1.2 GB to download, about 10 minutes for all the adds (longer if slow)" in (text)
    assert "B/s" not in text  # no rate in MB/s, which read as a link speed


def test_the_add_preview_names_both_numbers_when_the_disk_is_short(
    ctx_factory, tmp_path, monkeypatch
):
    stack = sized_stack(tmp_path, "a")
    stack.recorder.free = 1_000_000_000
    use(monkeypatch, stack)
    with pytest.raises(SetupError) as caught:
        changes.REGISTRY["release-add"].preview(ctx_factory(), {"release": "b"})
    assert caught.value.code == "EMB-91"
    assert human_size(B_DOWNLOAD + B_DISK) in caught.value.friendly
    assert "1.0 GB" in caught.value.friendly


def test_the_add_preview_of_a_release_not_offered_is_emb46(ctx_factory, tmp_path, monkeypatch):
    use(monkeypatch, sized_stack(tmp_path, "a"))
    with pytest.raises(SetupError) as caught:
        changes.REGISTRY["release-add"].preview(ctx_factory(), {"release": "zz"})
    assert caught.value.code == "EMB-46"


def test_the_add_preview_on_a_legacy_install_is_emb49(ctx_factory, tmp_path, monkeypatch):
    stack, _fakes = sized_legacy(tmp_path)
    use(monkeypatch, stack)
    with pytest.raises(SetupError) as caught:
        changes.REGISTRY["release-add"].preview(ctx_factory(), {"release": "b"})
    assert caught.value.code == "EMB-49"


def test_the_drop_preview_gives_counts_journal_temporary_disk_and_undo(
    ctx_factory, tmp_path, monkeypatch
):
    stack = sized_stack(tmp_path, "a", "b")
    use(monkeypatch, stack)
    preview = changes.REGISTRY["release-drop"].preview(ctx_factory(), {"release": "b"})
    text = text_of(preview)
    points = sum(1 for p in stack.qclient.points.values() if p["payload"]["release"] == "b")
    assert f"{points} points" in text
    assert "journal" in text and "temporary disk" in text
    journal = (
        stack.state_dir / "releases" / "backups" / "drop-b-2026-12-05T12-00-00+00-00.jsonl.zst"
    )
    assert str(journal) in preview.backup
    assert preview.undo == "embeddington releases add b (a fresh download)"
    assert fx.CANARY not in json.dumps(preview.to_dict())


def test_the_drop_preview_of_a_release_no_longer_offered_says_it_cannot_be_undone(
    ctx_factory, tmp_path, monkeypatch
):
    """R43: the feed no longer offers it, so adding it back is impossible."""
    stack = sized_stack(tmp_path, "a", "b")
    stack.index = sized_index(drop=("b",))
    use(monkeypatch, stack)
    preview = changes.REGISTRY["release-drop"].preview(ctx_factory(), {"release": "b"})
    assert "can't be undone" in text_of(preview)
    assert "no longer offers" in text_of(preview)


def test_the_drop_preview_of_the_last_release_is_emb47(ctx_factory, tmp_path, monkeypatch):
    use(monkeypatch, sized_stack(tmp_path, "a"))
    with pytest.raises(SetupError) as caught:
        changes.REGISTRY["release-drop"].preview(ctx_factory(), {"release": "a"})
    assert caught.value.code == "EMB-47"


def test_the_migrate_preview_names_the_backup_folder_total_download_and_backup_disk(
    ctx_factory, tmp_path, monkeypatch
):
    stack, fakes = sized_legacy(tmp_path)
    use(monkeypatch, stack, fakes)
    preview = changes.REGISTRY["release-migrate"].preview(ctx_factory(), {"releases": "all"})
    text = text_of(preview)
    folder = stack.state_dir / "releases" / "backups" / "migrate-2026-12-05T12-00-00+00-00"
    assert str(folder) in preview.backup
    assert human_size(A_DOWNLOAD + B_DOWNLOAD) in text  # "1.2 GB" in all
    backup = release_changes.backup_estimate(points=3, documents=5)
    assert human_size(A_DISK + B_DISK + backup) in text
    assert "backup" in text and human_size(backup) in text
    assert preview.undo == "embeddington releases migrate --undo"


def test_the_migrate_preview_refuses_an_install_with_releases(ctx_factory, tmp_path, monkeypatch):
    use(monkeypatch, sized_stack(tmp_path, "a"))
    with pytest.raises(SetupError) as caught:
        changes.REGISTRY["release-migrate"].preview(ctx_factory(), {"releases": "all"})
    assert caught.value.code == "EMB-95"


def test_the_migrate_preview_of_a_name_not_offered_is_emb46(ctx_factory, tmp_path, monkeypatch):
    stack, fakes = sized_legacy(tmp_path)
    use(monkeypatch, stack, fakes)
    with pytest.raises(SetupError) as caught:
        changes.REGISTRY["release-migrate"].preview(ctx_factory(), {"releases": "a,zz"})
    assert caught.value.code == "EMB-46"


def test_no_preview_writes_anything(ctx_factory, tmp_path, monkeypatch):
    stack = sized_stack(tmp_path, "a", "b")
    use(monkeypatch, stack)
    before = stack.snapshot()
    ctx = ctx_factory()
    changes.REGISTRY["release-drop"].preview(ctx, {"release": "b"})
    changes.REGISTRY["release-readd"].preview(ctx, {"release": "b"})
    assert stack.snapshot() == before


# --- is_done, from the state alone ---


def test_is_done_reads_the_state(ctx_factory, tmp_path, monkeypatch):
    stack = sized_stack(tmp_path, "a")
    seen = use(monkeypatch, stack)
    ctx = ctx_factory()
    add, drop = changes.REGISTRY["release-add"], changes.REGISTRY["release-drop"]
    readd = changes.REGISTRY["release-readd"]
    assert add.is_done(ctx, {"release": "a"}) and not add.is_done(ctx, {"release": "b"})
    assert drop.is_done(ctx, {"release": "b"}) and not drop.is_done(ctx, {"release": "a"})
    assert readd.is_done(ctx, {"release": "a"})  # held, whole, last added
    state_mod.restoring_path(stack.state_dir, "a").write_text("{}\n")
    assert not readd.is_done(ctx, {"release": "a"})  # its add did not finish
    assert not seen  # no feed, no store: the state alone


def test_a_readd_the_update_asked_for_is_not_done_until_it_runs(ctx_factory, tmp_path):
    stack = sized_stack(tmp_path, "a")
    current = state_mod.load(stack.state_dir)
    current.held["a"].last_update = {"at": fx.NOW, "outcome": "needs-readd", "applied": 0}
    state_mod.save(stack.state_dir, current)
    assert not changes.REGISTRY["release-readd"].is_done(ctx_factory(), {"release": "a"})


def test_a_readd_is_done_once_an_update_filled_the_release_again(ctx_factory, tmp_path):
    """The nightly update proposed it, then a person's update brought the data back (#266)."""
    stack = sized_stack(tmp_path, "a")
    current = state_mod.load(stack.state_dir)
    for outcome, done in (("failed", False), ("refilled", True)):
        current.held["a"].last_update = {"at": fx.NOW, "outcome": outcome, "applied": 0}
        state_mod.save(stack.state_dir, current)
        assert changes.REGISTRY["release-readd"].is_done(ctx_factory(), {"release": "a"}) is done


@pytest.mark.parametrize("gone", [("a",), ("a", "b")])
def test_the_readd_preview_asks_for_the_room_the_add_asks_for(
    ctx_factory, tmp_path, monkeypatch, gone
):
    """On a Mac an install whose data is all gone needs a first add's room (#266)."""
    from consumer.releases import add as add_mod

    monkeypatch.setattr(add_mod, "_on_mac", lambda: True)
    stack = sized_stack(tmp_path, "a", "b")
    use(monkeypatch, stack)
    current = state_mod.load(stack.state_dir)
    if len(gone) == 2:
        stack.qclient.points.clear()
        for docs in stack.live.collections.values():
            docs.clear()
    needed = add_mod.disk_needed(stack.index.get("a"), first=len(gone) == 2)
    found, _free = release_changes._disk(
        stack.recorder.ops(), wiring(stack), stack.index.get("a"), current
    )
    assert found == needed


def test_migrate_and_undo_are_done_by_the_state(ctx_factory, tmp_path):
    stack, _fakes = sized_legacy(tmp_path)
    ctx = ctx_factory()
    migrate, undo = changes.REGISTRY["release-migrate"], changes.REGISTRY["release-migrate-undo"]
    assert not migrate.is_done(ctx, {"releases": "all"})
    assert undo.is_done(ctx, {})  # no release state: nothing to undo
    state_mod.save(
        stack.state_dir,
        state_mod.ReleaseState(
            held={"a": state_mod.HeldRelease("a", "follow-current", cursor="x")},
            migrated_at=fx.NOW,
            migrate_backup="migrate-x",
        ),
    )
    assert migrate.is_done(ctx, {"releases": "all"})
    assert not undo.is_done(ctx, {})


def test_is_done_on_a_damaged_state_is_the_state_card(ctx_factory, tmp_path):
    stack = sized_stack(tmp_path, "a")
    state_mod.state_path(stack.state_dir).write_text("{not json")
    with pytest.raises(SetupError) as caught:
        changes.REGISTRY["release-add"].is_done(ctx_factory(), {"release": "b"})
    assert caught.value.code == "EMB-92"


def test_every_engine_error_class_is_an_embeddington_error():
    """The mapping's EmbeddingtonError fallback (EMB-45) sits after every engine class."""
    for cls in _engine_error_classes():
        assert issubclass(cls, EmbeddingtonError), cls


# --- the production wiring ---


def test_connect_wires_this_machines_stack_and_the_published_index(ctx_factory, monkeypatch):
    """The defaults ``connect`` fills in, checked without a network or a store connection."""
    from consumer import fetcher as fetcher_mod
    from consumer import writers
    from consumer.releases import index as index_mod
    from embeddington.apply.schema_names import resolve_schema_names
    from installer import stack as stack_mod

    seen = {}

    class Fetcher:
        pass

    def read_password(path):
        seen["env"] = path
        return fx.CANARY

    def fetch_index(fetcher, repo):
        seen["fetcher"], seen["repo"] = fetcher, repo
        return sized_index()

    monkeypatch.setattr(stack_mod, "read_password", read_password)
    monkeypatch.setattr(fetcher_mod, "HttpFetcher", Fetcher)
    monkeypatch.setattr(index_mod, "fetch_index", fetch_index)
    monkeypatch.setattr(
        writers.QdrantConsumerWriter, "connect", classmethod(lambda cls, *a, **k: ("q", a, k))
    )
    monkeypatch.setattr(
        writers.ArangoConsumerWriter, "connect", classmethod(lambda cls, *a, **k: ("a", a, k))
    )
    ctx = ctx_factory()
    w = release_changes.connect(ctx)
    v3 = resolve_schema_names("v3")
    assert seen["env"] == ctx.repo_root / "consumer" / ".env"
    assert seen["repo"] == fx.REPO and isinstance(seen["fetcher"], Fetcher)
    e = w.endpoints
    assert (e.qdrant_url, e.collection) == ("http://127.0.0.1:6333", "technology")
    assert (e.arango_url, e.database, e.username) == (
        "http://127.0.0.1:8529",
        "technology_kg",
        "root",
    )
    assert (e.password, e.kg_schema) == (fx.CANARY, "v3")
    assert w.qdrant == ("q", ("http://127.0.0.1:6333", "technology"), {})
    assert w.arango == (
        "a",
        ("http://127.0.0.1:8529", "technology_kg", "root", fx.CANARY),
        {"entities": v3["entities"], "relationships": v3["relationships"]},
    )
    assert w.work_dir == ctx.state_dir() / "work"
    assert w.index.names() == ["a", "b"]
    assert (w.add_ops, w.migrate_ops) == (None, None)  # the real ops, built from the endpoints


# --- WSL2: the Windows drive counts (#215) ----------------------------------------------


def _real_ops_of(how, ctx, stack, monkeypatch):
    """The adds' real ops as the release changes or the import build them."""
    real = release_changes.Wiring(
        index=stack.index, endpoints=fx.ENDPOINTS, qdrant=None, arango=None,
        client_for=None, work_dir=stack.work_dir,
    )  # fmt: skip
    if how == "release_changes":
        return release_changes._add_ops(ctx, real)
    monkeypatch.setattr(release_import.runner, "run", ctx.run)
    monkeypatch.setattr(release_import.context, "this_platform", lambda: ctx.platform)
    monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])
    return release_import._engine_ops(real)


@pytest.mark.parametrize("how", ["release_changes", "release_import"])
@pytest.mark.parametrize(("platform", "free"), [("wsl2", 2), ("linux", 900)])
def test_adding_a_release_counts_the_windows_drive(
    ctx_factory, tmp_path, monkeypatch, how, platform, free
):
    played = small_drive(monkeypatch)
    ctx = ctx_factory(run=played, platform=platform, env=ENV)
    ops = _real_ops_of(how, ctx, sized_stack(tmp_path), monkeypatch)
    assert ops.free_space(tmp_path / "not" / "there" / "yet") == free * 2**30
    assert len(played.calls) == (platform == "wsl2")


def test_a_migrates_adds_count_the_windows_drive(ctx_factory, tmp_path, monkeypatch):
    """Its real ops bring ops for the adds along, which only see the virtual disk."""
    from consumer.releases import migrate as migrate_mod

    stack, fakes = sized_legacy(tmp_path)
    w = dataclasses.replace(wiring(stack, fakes), add_ops=None, migrate_ops=None)
    monkeypatch.setattr(release_changes, "connect", lambda _ctx: w)
    seen = {}

    def migrate(*_choices, ops, **_how):
        seen["free"] = ops.add.free_space(tmp_path)
        raise StoreWriteError("far enough")

    monkeypatch.setattr(migrate_mod, "migrate", migrate)
    ctx = ctx_factory(run=small_drive(monkeypatch), platform="wsl2", env=ENV)
    with pytest.raises(SetupError):
        changes.REGISTRY["release-migrate"].apply(ctx, {"releases": "a"})
    assert seen == {"free": 2 * 2**30}


def test_a_full_windows_drive_says_that_the_disk_filled_up(tmp_path, monkeypatch):
    """Linux still sees room on its virtual disk, which can't grow any more."""
    monkeypatch.setattr(release_cards.runner, "run", small_drive(monkeypatch))
    monkeypatch.setattr(release_cards.context, "this_platform", lambda: "wsl2")
    monkeypatch.setenv("WSL_DISTRO_NAME", ENV["WSL_DISTRO_NAME"])
    err = release_cards.release_error(OSError(errno.EIO, "I/O error"), work_dir=tmp_path)
    assert err.code == "EMB-91" and "2.1 GB is free on the Windows drive now" in err.friendly
    assert err.fix.startswith("Free some space on the Windows drive, then run")


@pytest.mark.parametrize("step", ["preview", "apply"])
@pytest.mark.parametrize("kind", ["release-add", "release-readd"])
@pytest.mark.parametrize("platform", ["wsl2", "linux"])
def test_a_refused_add_says_which_disk_is_short(
    ctx_factory, tmp_path, monkeypatch, platform, kind, step
):
    """Room made on Linux' virtual disk doesn't help when Windows' drive is the one that is full."""
    stack = sized_stack(tmp_path, "a")
    w = dataclasses.replace(wiring(stack), add_ops=None)  # the real ops ask for the free space
    monkeypatch.setattr(release_changes, "connect", lambda _ctx: w)
    played = small_drive(monkeypatch, free=1_000_000_000)
    if platform == "linux":
        here = SimpleNamespace(total=9, used=8, free=1_000_000_000)
        monkeypatch.setattr(windows_side.shutil, "disk_usage", lambda _path: here)
    ctx = ctx_factory(run=played, platform=platform, env=ENV)
    with pytest.raises(SetupError) as caught:
        getattr(changes.REGISTRY[kind], step)(ctx, {"release": "b"})
    err, short = caught.value, human_size(B_DOWNLOAD + B_DISK - 1_000_000_000)
    assert err.code == "EMB-91"
    if platform == "wsl2":
        assert "only 1.0 GB is free on the Windows drive. Nothing was changed." in err.friendly
        assert err.fix.startswith(f"Free at least {short} on the Windows drive, then run the same")
        assert len(played.calls) == 1  # the card doesn't ask again
    else:
        assert "only 1.0 GB is free. Nothing was changed." in err.friendly
        assert err.fix.startswith(f"Free at least {short} on the disk that holds {w.work_dir}, ")
