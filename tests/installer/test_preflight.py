"""Preflight: every check individually, then the aggregate."""

from types import SimpleNamespace

from installer import preflight, windows_side
from installer.runner import RunResult
from tests.installer.conftest import FakeHttp, FakeRun


def usage(free_gb):
    class U:
        free = free_gb * 2**30
        total = 100 * 2**30
        used = total - free

    return lambda path: U()


def closed_ports(*open_ports):
    """connect(port) -> True if something is listening."""
    return lambda port: port in open_ports


def run_all(run=None, http=None, *, disk=50, py=(3, 12, 4), ports=(), services=None):
    return preflight.run_preflight(
        run or FakeRun(),
        http or FakeHttp(),
        disk_path="/",
        version_info=py,
        disk_usage=usage(disk),
        connect=closed_ports(*ports),
        running=lambda: services,
    )


def by_name(results, name):
    return next(r for r in results if r.name == name)


def test_python_ok_and_too_old():
    assert by_name(run_all(py=(3, 12, 4)), "python").ok
    assert not by_name(run_all(py=(3, 11, 9)), "python").ok


def test_disk_fatal_warn_and_ok():
    assert not by_name(run_all(disk=2), "disk").ok
    low = by_name(run_all(disk=8), "disk")
    assert low.ok and low.warn  # between 3 and 12 GB: proceed with a warning
    fine = by_name(run_all(disk=50), "disk")
    assert fine.ok and not fine.warn


def test_free_ports_are_ok():
    results = run_all(ports=())
    for port in preflight.PORT_SERVICES:
        assert by_name(results, f"port {port}").ok


def test_our_qdrant_on_6333_is_ok():
    http = FakeHttp({":6333/collections": (200, '{"result": {"collections": []}}')})
    row = by_name(run_all(http=http, ports=(6333,), services={"qdrant"}), "port 6333")
    assert row.ok and not row.warn and "already ours" in row.detail


def test_6334_goes_by_the_rest_port_beside_it():
    # 6334 is gRPC, which can't be asked over HTTP.
    ours = FakeHttp({":6333/collections": (200, '{"result": {"collections": []}}')})
    rows = run_all(http=ours, ports=(6333, 6334), services={"qdrant"})
    assert by_name(rows, "port 6334").ok
    assert not by_name(run_all(ports=(6334,)), "port 6334").ok  # 6333 free, 6334 held


def test_foreign_service_on_6333_is_not_ok():
    http = FakeHttp({":6333/collections": (200, "<html>hi from my other app</html>")})
    assert not by_name(run_all(http=http, ports=(6333,)), "port 6333").ok


def test_a_qdrant_that_asks_for_a_key_is_still_a_qdrant():
    """Without our key, or with another one: it is Qdrant, whoever's it is."""
    http = FakeHttp({":6333/collections": (401, "Must provide an API key or an Authorization")})
    row = by_name(run_all(http=http, ports=(6333,), services={"qdrant"}), "port 6333")
    assert row.ok and "already ours (qdrant)" in row.detail
    other = FakeHttp({":6333/collections": (401, "<html>Log in</html>")})
    row = by_name(run_all(http=other, ports=(6333,), services=set()), "port 6333")
    assert not row.ok and "isn't qdrant" in row.detail


def test_arango_401_counts_as_ours():
    http = FakeHttp({":8529/_api/version": (401, "")})
    row = by_name(run_all(http=http, ports=(8529,), services={"arango"}), "port 8529")
    assert row.ok and "already ours" in row.detail


def test_docker_check_reflects_docker_info_rc():
    ok_run = FakeRun([RunResult(0, "", "")])
    bad_run = FakeRun([RunResult(1, "", "Cannot connect to the Docker daemon")])
    assert by_name(run_all(run=ok_run), "docker").ok
    assert not by_name(run_all(run=bad_run), "docker").ok


def test_docker_row_carries_the_reason_the_daemon_was_unreachable():
    """The row the doctor prints is one of the two places a user reads this, so it
    must say why — "not reachable" is what sent people to debug the wrong layer."""
    run = FakeRun(
        [
            RunResult(1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock."),
            RunResult(1, "", ""),
            RunResult(1, "", ""),
        ]
    )
    assert "Cannot connect to the Docker daemon" in by_name(run_all(run=run), "docker").detail


def test_healthy_docker_row_costs_no_diagnosis():
    run = FakeRun([RunResult(0, "", "")])
    assert by_name(run_all(run=run), "docker").detail == "daemon reachable"
    asked = [c["cmd"] for c in run.calls]
    assert asked == [["docker", "info"], ["docker", "info", "--format", "{{.MemTotal}}"]]


def test_our_own_container_that_isnt_answering_yet_is_ours():
    """The search model's port accepts and resets while the model downloads. A second run
    must not call its own container a stranger and stop (EMB-24)."""

    def reset(_url, timeout=5):
        raise ConnectionResetError

    def embed_row(ours):
        rows = preflight.run_preflight(
            FakeRun(),
            reset,
            disk_path="/",
            disk_usage=usage(50),
            connect=closed_ports(8100),
            running=lambda: ours,
        )
        return by_name(rows, "port 8100")

    assert embed_row({"embed"}).ok and "ours" in embed_row({"embed"}).detail
    assert not embed_row({"qdrant"}).ok
    assert not embed_row(None).ok  # compose couldn't say


def _ports(running, *ports):
    """The port rows when every port in ``ports`` answers just as ours would."""
    rows = preflight.run_preflight(
        FakeRun(),
        lambda _url, timeout=5: (200, '{"result": {}}'),
        disk_path="/",
        disk_usage=usage(50),
        connect=closed_ports(*ports),
        running=running,
    )
    return {r.name: r for r in rows if r.name.startswith("port")}


def test_compose_is_not_asked_while_every_port_is_free():
    def never():
        raise AssertionError("asked for nothing")

    assert all(row.ok for row in _ports(never).values())


def test_compose_is_asked_once_however_many_ports_are_taken():
    asked = []
    _ports(lambda: asked.append(1) or {"qdrant", "arango", "embed"}, 6333, 6334, 8529, 8100)
    assert asked == [1]


def test_a_server_that_answers_like_ours_but_isnt_running_here_is_a_stranger():
    """Another project's container, or a tunnel to another server: answering the same way
    proves nothing, and an install that went on would write into it."""
    rows = _ports(lambda: {"embed"}, 6333, 6334, 8529, 8100)
    assert [rows[f"port {p}"].ok for p in (6333, 6334, 8529, 8100)] == [False, False, False, True]
    assert "another qdrant, not this install's" in rows["port 6333"].detail


def test_nobody_to_ask_whose_it_is_warns_instead_of_calling_it_ours():
    row = _ports(lambda: None, 6333)["port 6333"]
    assert row.ok and row.warn and "ours" not in row.detail and "couldn't ask" in row.detail


def test_the_disk_row_and_its_advice_name_the_windows_drive():
    def row(free_gb):
        drive = SimpleNamespace(free=windows_side.DriveBytes(free_gb * 2**30))
        rows = preflight.run_preflight(
            FakeRun(),
            FakeHttp(),
            disk_path="/",
            disk_usage=lambda _path: drive,
            connect=closed_ports(),
        )
        return by_name(rows, "disk")

    low = row(2)
    assert low.detail == "2 GB free on the Windows drive (it needs at least 3)"
    assert low.fix == "Free up at least 3 GB (12+ recommended) on the Windows drive and re-run."
    assert row(50).detail == "50 GB free on the Windows drive (want 12+ for comfort)"
