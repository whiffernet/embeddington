"""Unit tests for the Neo4j eval data staging tooling (no live stores touched)."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.neo4j_eval import stage_data
from tests.neo4j_eval.stage_data import (
    SCRATCH_ROOT,
    StageError,
    filter_kg_dump,
    restic_restore_cmd,
)

# Synthetic values: the real repository and stage path come from the operator's
# environment and are never committed.
FAKE_REPO = "sftp:backup-host.example:/restic"
FAKE_STAGE = "/srv/stage"


@pytest.fixture
def p_env(monkeypatch):
    monkeypatch.setenv("NEO4J_EVAL_RESTIC_REPO", FAKE_REPO)
    monkeypatch.setenv("NEO4J_EVAL_STAGE_ROOT", FAKE_STAGE)


def test_restic_cmd_is_read_only(p_env):
    cmd = restic_restore_cmd("latest", stage_data.p_includes(), SCRATCH_ROOT / "P" / "restic")
    assert cmd[:4] == ["restic", "-r", FAKE_REPO, "restore"]
    target = cmd[cmd.index("--target") + 1]
    assert target.startswith(str(SCRATCH_ROOT) + "/")
    assert not {"forget", "prune", "backup", "tag", "unlock"} & set(cmd)


@pytest.mark.parametrize(
    "bad",
    [FAKE_STAGE, "/tmp/x", str(SCRATCH_ROOT), str(SCRATCH_ROOT / ".." / "evil")],
)
def test_target_outside_scratch_rejected(bad, p_env):
    with pytest.raises(ValueError):
        restic_restore_cmd("latest", stage_data.p_includes(), Path(bad))


def test_includes_only_kg_and_technology(p_env):
    assert stage_data.p_includes() == [
        "/srv/stage/qdrant/technology.snapshot",
        "/srv/stage/arango/knowledge_graph",
    ]


@pytest.mark.parametrize("name", ["NEO4J_EVAL_RESTIC_REPO", "NEO4J_EVAL_STAGE_ROOT"])
def test_p_settings_have_no_default_and_fail_clearly(name, p_env, monkeypatch):
    monkeypatch.delenv(name)
    with pytest.raises(StageError, match=name):
        restic_restore_cmd("latest", stage_data.p_includes(), SCRATCH_ROOT / "P" / "restic")
    with pytest.raises(StageError, match=name):
        stage_data.resolve_snapshot_id("latest")


def test_stage_root_must_be_absolute(p_env, monkeypatch):
    monkeypatch.setenv("NEO4J_EVAL_STAGE_ROOT", "relative/stage")
    with pytest.raises(StageError, match="absolute"):
        stage_data.p_includes()


def test_scratch_root_comes_from_env_else_the_user_cache(monkeypatch, tmp_path):
    from tests.neo4j_eval import safety

    monkeypatch.setenv("NEO4J_EVAL_SCRATCH", str(tmp_path / "s"))
    assert safety.eval_scratch_root() == tmp_path / "s"
    monkeypatch.delenv("NEO4J_EVAL_SCRATCH")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert safety.eval_scratch_root() == tmp_path / "xdg" / "neo4j-eval-scratch"
    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert safety.eval_scratch_root() == tmp_path / "home" / ".cache" / "neo4j-eval-scratch"


def test_secure_scratch_creates_a_private_dir(tmp_path):
    import stat

    from tests.neo4j_eval import safety

    root = tmp_path / "cache" / "neo4j-eval-scratch"
    assert safety.secure_scratch_root(root) == root
    st = root.lstat()
    assert stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700
    assert safety.secure_scratch_root(root) == root  # idempotent on a good dir


def test_secure_scratch_rejects_a_symlink(tmp_path):
    from tests.neo4j_eval import safety

    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(safety.ScratchDirError, match="symlink"):
        safety.secure_scratch_root(link)


def test_secure_scratch_rejects_a_non_directory(tmp_path):
    from tests.neo4j_eval import safety

    f = tmp_path / "file"
    f.write_text("x")
    with pytest.raises(safety.ScratchDirError, match="not a directory"):
        safety.secure_scratch_root(f)


@pytest.mark.parametrize(
    "mode", [0o770, 0o707, 0o777, 0o720, 0o702, 0o755, 0o750, 0o705, 0o740, 0o701, 0o710]
)
def test_secure_scratch_rejects_any_group_or_other_access(tmp_path, mode):
    """Production restores live here: any group/other bit (r, w or x) is refused."""
    from tests.neo4j_eval import safety

    d = tmp_path / "d"
    d.mkdir()
    d.chmod(mode)
    with pytest.raises(safety.ScratchDirError, match="accessible to group or others"):
        safety.secure_scratch_root(d)


def test_secure_scratch_rejects_another_owner(tmp_path, monkeypatch):
    import os

    from tests.neo4j_eval import safety

    d = tmp_path / "d"
    d.mkdir(mode=0o700)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(d).st_uid + 1)
    with pytest.raises(safety.ScratchDirError, match="owned by uid"):
        safety.secure_scratch_root(d)


def test_secure_scratch_checks_an_explicit_env_dir_too(tmp_path, monkeypatch):
    from tests.neo4j_eval import safety

    d = tmp_path / "shared"
    d.mkdir()
    d.chmod(0o777)
    monkeypatch.setenv("NEO4J_EVAL_SCRATCH", str(d))
    with pytest.raises(safety.ScratchDirError):
        safety.secure_scratch_root()


def test_filter_kg_dump_keeps_only_v3(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    names = [
        "dump.json",
        "ENCRYPTION",
        "entities_v3_abc.data.json.gz",
        "entities_v3_abc.structure.json",
        "relationships_v3_def.data.json.gz",
        "relationships_v3_def.structure.json",
        "entities_v3_search.view.json",
        "entities_v2_search.view.json",
        "entities_v2_zzz.structure.json",
        "documents_1.structure.json",
        "entities_backup_cat1_2025_x.structure.json",
    ]
    for n in names:
        (src / n).write_text("x")
    copied = filter_kg_dump(src, dst, "v3")
    assert "entities_v3_search.view.json" in copied
    assert not any("v2" in n or "documents" in n or "backup" in n for n in copied)
    assert len(copied) == 7


def test_filter_kg_dump_missing_collection(tmp_path):
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "dump.json").write_text("{}")
    with pytest.raises(FileNotFoundError):
        filter_kg_dump(tmp_path / "s", tmp_path / "d", "v3")


def test_main_runs_preflight_first(monkeypatch):
    calls = []
    monkeypatch.setattr(
        stage_data, "preflight", lambda: (_ for _ in ()).throw(RuntimeError("low mem"))
    )
    monkeypatch.setattr(stage_data, "stage_p", lambda s: calls.append("stage"))
    with pytest.raises(RuntimeError):
        stage_data.main(["P"])
    assert calls == []


def test_main_refuses_an_unsafe_scratch_root(monkeypatch, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    monkeypatch.setattr(stage_data, "preflight", lambda: None)
    monkeypatch.setattr(stage_data, "SCRATCH_ROOT", shared)
    monkeypatch.setattr(stage_data, "stage_p", lambda s: pytest.fail("must not stage"))
    from tests.neo4j_eval.safety import ScratchDirError

    with pytest.raises(ScratchDirError, match="accessible to group or others"):
        stage_data.main(["P"])


def test_endpoints_are_allowed_test_ports():
    stage_data.assert_test_endpoint(stage_data.QDRANT_URL)
    stage_data.assert_test_endpoint(stage_data.ARANGO_URL)


def test_load_test_env_parses_without_exposing(tmp_path):
    f = tmp_path / "t.env"
    f.write_text("# c\nA=1\nexport B='two'\n")
    assert stage_data.load_test_env(f) == {"A": "1", "B": "two"}


NAMES = {
    "entities": "entities_v3",
    "relationships": "relationships_v3",
    "search_view": "entities_v3_search",
}


def _counts(**kw):
    base = {"qdrant_points": 5, "entities": 3, "edges": 2, "view_present": True}
    return lambda *_a: {**base, **kw}


def test_manifest_ok():
    m = stage_data.stage_manifest("P", "abc", NAMES, "pw", reader=_counts())
    assert (m["source"], m["qdrant_points"], m["arango_database"]) == ("abc", 5, "knowledge_graph")


@pytest.mark.parametrize(
    "kw", [{"qdrant_points": 0}, {"entities": 0}, {"edges": 0}, {"view_present": False}]
)
def test_manifest_rejects_zero_or_missing_view(kw):
    with pytest.raises(stage_data.StageError):
        stage_data.stage_manifest("P", "abc", NAMES, "pw", reader=_counts(**kw))


def test_main_returns_nonzero_on_stage_error(monkeypatch, tmp_path):
    monkeypatch.setattr(stage_data, "preflight", lambda: None)
    monkeypatch.setattr(stage_data, "SCRATCH_ROOT", tmp_path)

    def boom(_s):
        raise stage_data.StageError("zero")

    monkeypatch.setattr(stage_data, "stage_p", boom)
    assert stage_data.main(["P"]) == 1


class _Ops:
    def __init__(self):
        self.calls = []

    def restore_qdrant_bundle(self, *a):
        self.calls.append(("bundle", a))

    def restore_qdrant_snapshot(self, *a):
        self.calls.append(("snapshot", a))

    def decompress(self, p):
        return "dec:" + str(p)


def test_restore_c_qdrant_bundle():
    ops = _Ops()
    cfg = {"size": 1}
    stage_data.restore_c_qdrant(ops, {"format": "bundle", "qdrant_collection": cfg}, Path("a"), "c")
    assert ops.calls == [("bundle", (stage_data.QDRANT_URL, "c", Path("a"), cfg))]


def test_restore_c_qdrant_snapshot():
    ops = _Ops()
    stage_data.restore_c_qdrant(ops, {}, Path("a"), "c")
    assert ops.calls == [("snapshot", (stage_data.QDRANT_URL, "c", "dec:a"))]


def test_restic_password_file_required(monkeypatch, tmp_path):
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", str(tmp_path / "nope"))
    with pytest.raises(stage_data.StageError):
        stage_data.ensure_restic_password_file()
    f = tmp_path / "pw"
    f.write_text("x")
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", str(f))
    assert stage_data.ensure_restic_password_file() == f


def test_resolve_snapshot_pins_concrete_id(monkeypatch, p_env):
    import json
    import subprocess

    snaps = [
        {"id": "a" * 64, "short_id": "aaaa", "time": "1"},
        {"id": "b" * 64, "short_id": "bbbb", "time": "2"},
    ]
    seen = {}

    def fake(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, json.dumps(snaps), "")

    monkeypatch.setattr(stage_data.subprocess, "run", fake)
    assert stage_data.resolve_snapshot_id("latest") == "b" * 64
    assert seen["cmd"][seen["cmd"].index("--path") + 1] == FAKE_STAGE
    assert seen["cmd"][:3] == ["restic", "-r", FAKE_REPO]
    assert stage_data.resolve_snapshot_id("aaaa") == "a" * 64
    with pytest.raises(stage_data.StageError):
        stage_data.resolve_snapshot_id("zzzz")


VIEW = {
    "name": "entities_v3_search",
    "type": "arangosearch",
    "id": "9",
    "links": {
        "entities_v3": {"fields": {"name": {"analyzers": ["text_en", "norm_en", "identity"]}}}
    },
    "commitIntervalMsec": 1000,
}


class _DB:
    def __init__(self, analyzers=None):
        self._an = list(analyzers or [])
        self.log = []

    def analyzers(self):
        return list(self._an)

    def create_analyzer(self, name, analyzer_type, properties, features):
        self.log.append(("analyzer", name))
        self._an.append(
            {"name": f"knowledge_graph::{name}", "properties": properties, "features": features}
        )

    def delete_view(self, name, ignore_missing=False):
        self.log.append(("drop_view", name))

    def create_arangosearch_view(self, name, properties):
        self.log.append(("view", name, sorted(properties)))


def test_analyzer_created_before_view(tmp_path):
    p = tmp_path / "v.view.json"
    p.write_text(__import__("json").dumps(VIEW))
    db = _DB()
    created = stage_data.ensure_analyzers_and_view(db, "knowledge_graph", p)
    assert created == ["norm_en"]
    kinds = [e[0] for e in db.log]
    assert kinds.index("analyzer") < kinds.index("view")
    assert db.log[-1] == ("view", "entities_v3_search", ["commitIntervalMsec", "links"])


def test_unknown_analyzer_raises():
    view = {"links": {"x": {"analyzers": ["knowledge_graph::mystery"]}}}
    with pytest.raises(stage_data.StageError):
        stage_data.ensure_analyzers(_DB(), "knowledge_graph", view)


def test_analyzer_idempotent_rerun():
    db = _DB()
    assert stage_data.ensure_analyzers(db, "knowledge_graph", VIEW) == ["norm_en"]
    assert stage_data.ensure_analyzers(db, "knowledge_graph", VIEW) == []
    assert [e for e in db.log if e[0] == "analyzer"] == [("analyzer", "norm_en")]


def test_conflicting_analyzer_raises():
    bad = {
        "name": "knowledge_graph::norm_en",
        "features": ["frequency", "norm"],
        "properties": {"locale": "en", "case": "upper", "accent": False},
    }
    with pytest.raises(stage_data.StageError):
        stage_data.ensure_analyzers(_DB([bad]), "knowledge_graph", VIEW)


def test_ensure_analyzers_cli_guards(monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(stage_data, "SCRATCH_ROOT", tmp_path)
    monkeypatch.setattr(stage_data, "preflight", lambda: order.append("preflight"))
    monkeypatch.setattr(stage_data, "ensure_analyzers_cli", lambda d: order.append(d) or [])
    assert stage_data.main(["P", "--ensure-analyzers"]) == 0
    assert order == ["preflight", "P"]


def test_unqualified_norm_en_created_when_only_builtins_exist():
    """Live regression: dump refs are unqualified; only built-ins exist in the DB."""
    builtins = [
        {"name": n, "properties": {}, "features": []} for n in ("identity", "text_en", "text_de")
    ]
    db = _DB(builtins)
    assert stage_data.view_analyzer_refs(VIEW, "knowledge_graph") == {"norm_en"}
    assert stage_data.ensure_analyzers(db, "knowledge_graph", VIEW) == ["norm_en"]
    assert ("analyzer", "norm_en") in db.log


def test_post_check_fails_if_analyzer_absent():
    class Lossy(_DB):
        def create_analyzer(self, *a, **k):
            pass

    with pytest.raises(stage_data.StageError):
        stage_data.ensure_analyzers(Lossy(), "knowledge_graph", VIEW)


class _DropDB:
    def __init__(self, have):
        self.have, self.log = set(have), []

    def has_collection(self, n):
        return n in self.have

    def delete_collection(self, n):
        self.log.append(("coll", n))

    def delete_view(self, n, ignore_missing=False):
        self.log.append(("view", n))


def test_drop_guard_only_technology_kg():
    for bad in ("knowledge_graph", "_system", "other"):
        db = _DropDB(["entities_v3"])
        with pytest.raises(stage_data.StageError):
            stage_data.drop_stage_collections(db, bad, stage_data.ARANGO_URL, NAMES)
        assert db.log == []


def test_drop_guard_rejects_prod_endpoint():
    with pytest.raises(__import__("tests.neo4j_eval.safety", fromlist=["x"]).UnsafeEndpointError):
        stage_data.drop_stage_collections(
            _DropDB([]), "technology_kg", "http://localhost:8529", NAMES
        )


def test_drop_idempotent_technology_kg():
    db = _DropDB(["entities_v3", "relationships_v3"])
    assert stage_data.drop_stage_collections(db, "technology_kg", stage_data.ARANGO_URL, NAMES) == [
        "entities_v3",
        "relationships_v3",
    ]
    assert (
        stage_data.drop_stage_collections(
            _DropDB([]), "technology_kg", stage_data.ARANGO_URL, NAMES
        )
        == []
    )


def test_filter_for_c_excludes_other_generation_view(tmp_path):
    src, dst = tmp_path / "s", tmp_path / "d"
    src.mkdir()
    for n in [
        "dump.json",
        "ENCRYPTION",
        "entities_v3_a.structure.json",
        "entities_v3_a.data.json.gz",
        "relationships_v3_b.structure.json",
        "relationships_v3_b.data.json.gz",
        "entities_v3_search.view.json",
        "entities_v2_search.view.json",
    ]:
        (src / n).write_text("x")
    copied = stage_data.filter_kg_dump(src, dst, "v3")
    assert "entities_v2_search.view.json" not in copied
    assert "entities_v3_search.view.json" in copied
    assert stage_data._view_path("C", dst).name == "entities_v3_search.view.json"
