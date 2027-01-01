"""Stack step: env generation (password hygiene), compose, readiness waits."""

import itertools
import os
import types

import pytest

from installer import cli, errors, stack
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeHttp, FakeRun


@pytest.fixture(autouse=True)
def own_containers(monkeypatch):
    """Whose they are is asked right before a start, and tested in test_container_owner.py."""
    monkeypatch.setattr(stack.container_owner, "require_own", lambda _run, _folder: None)


def test_ensure_env_file_generates_600_and_never_echoes(tmp_path, capsys):
    env = stack.ensure_env_file(tmp_path, token_fn=lambda n: "sekrit-token")
    body = env.read_text()
    assert "ARANGO_ROOT_PASSWORD=sekrit-token" in body
    assert (env.stat().st_mode & 0o777) == 0o600
    assert "sekrit-token" not in capsys.readouterr().out


def test_a_new_env_file_keeps_the_stores_to_this_computer(tmp_path):
    env = stack.ensure_env_file(tmp_path, token_fn=lambda n: "t")
    assert "EMBEDDINGTON_BIND_ADDRESS=127.0.0.1\n" in env.read_text()


KEY = "QDRANT__SERVICE__API_KEY"


def test_a_new_env_file_has_a_qdrant_key(tmp_path):
    tokens = iter(["password", "qdrant-key"])
    text = stack.ensure_env_file(tmp_path, token_fn=lambda n: next(tokens)).read_text()
    assert "ARANGO_ROOT_PASSWORD=password\n" in text and f"{KEY}=qdrant-key\n" in text


@pytest.mark.parametrize("line", ["", f"{KEY}=\n", f"{KEY}=   \n"])
def test_starting_the_containers_makes_a_key_when_there_is_none(tmp_path, line):
    """A blank one would lock everybody out: Qdrant then refuses every key."""
    env = tmp_path / ".env"
    env.write_text(f"ARANGO_ROOT_PASSWORD=pw\n{line}OTHER=1\n")
    env.chmod(0o600)
    during = []
    stack.compose_up(
        lambda *a, **k: during.append(env.read_text()) or RunResult(0, "", ""), tmp_path
    )
    key = stack.env_file.read_key(env, KEY)
    assert len(key) >= 32 and f"{KEY}={key}\n" in during[0]  # there before Qdrant starts
    assert env.read_text().count(KEY) == 1 and "OTHER=1\n" in env.read_text()
    assert env.stat().st_mode & 0o777 == 0o600
    stack.compose_up(FakeRun(), tmp_path)
    assert stack.env_file.read_key(env, KEY) == key  # made once


def test_compose_is_handed_the_key_in_the_file_whatever_the_shell_exports(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY, "CANARY-exported")
    (tmp_path / ".env").write_text(f"ARANGO_ROOT_PASSWORD=pw\n{KEY}=CANARY-file\n")
    run = FakeRun()
    stack.compose_up(run, tmp_path)
    assert run.calls[0]["env"][KEY] == "CANARY-file"


def test_a_key_qdrant_refuses_stops_the_wait_and_says_what_to_do():
    http = FakeHttp({":6333/collections": (401, "Must provide an API key")})
    with pytest.raises(SetupError) as err:
        stack.wait_for_services(
            buffer_console(), http, sleep=lambda _s: None, clock=itertools.count(0, 600).__next__
        )
    assert err.value.code == "EMB-33" and KEY in err.value.fix
    assert "embeddington start" in err.value.fix


def test_the_person_is_told_once_that_qdrant_has_a_key_now(tmp_path):
    (tmp_path / ".env").write_text("ARANGO_ROOT_PASSWORD=pw\n")
    for _ in range(2):  # until somebody has said it, whatever ends the runs
        assert stack.compose_up(FakeRun(), tmp_path) is True
    stack.key_note_told(tmp_path)
    assert stack.compose_up(FakeRun(), tmp_path) is False


def test_a_key_made_by_a_start_that_failed_is_told_by_the_first_that_works(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ARANGO_ROOT_PASSWORD=pw\nOTHER=1\n")
    env.chmod(0o600)
    for _ in range(2):
        with pytest.raises(SetupError):
            stack.compose_up(FakeRun([RunResult(1, "", "no space")]), tmp_path)
    key = stack.env_file.read_key(env, KEY)
    assert stack.compose_up(FakeRun(), tmp_path) is True
    stack.key_note_told(tmp_path)
    assert stack.compose_up(FakeRun(), tmp_path) is False
    assert env.read_text() == f"ARANGO_ROOT_PASSWORD=pw\nOTHER=1\n{KEY}={key}\n"
    assert env.stat().st_mode & 0o777 == 0o600


def test_a_new_install_is_told_of_no_key_though_its_first_start_failed(tmp_path):
    stack.ensure_env_file(tmp_path)
    with pytest.raises(SetupError):
        stack.compose_up(FakeRun([RunResult(1, "", "no space")]), tmp_path)
    assert stack.compose_up(FakeRun(), tmp_path) is False


def test_ticking_off_the_note_keeps_a_linked_env_file(tmp_path):
    real = tmp_path / "elsewhere.env"
    real.write_text("ARANGO_ROOT_PASSWORD=pw\n")
    folder = tmp_path / "consumer"
    folder.mkdir()
    (folder / ".env").symlink_to(real)
    assert stack.compose_up(FakeRun(), folder) is True
    stack.key_note_told(folder)
    assert (folder / ".env").is_symlink() and KEY in real.read_text()
    assert stack.compose_up(FakeRun(), folder) is False


def test_a_note_that_cant_be_ticked_off_stops_no_run(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("ARANGO_ROOT_PASSWORD=pw\n")

    def full(*_args):
        raise OSError("no space")

    assert stack.compose_up(FakeRun(), tmp_path) is True
    monkeypatch.setattr(stack.env_file, "remove_line", full)
    stack.key_note_told(tmp_path)
    stack.key_note_told(tmp_path / "no such folder")


def test_a_failed_start_never_shows_the_key(tmp_path):
    (tmp_path / ".env").write_text(f"ARANGO_ROOT_PASSWORD=pw\n{KEY}=CANARY-qdrant\n")
    run = FakeRun(
        [RunResult(1, "", ""), RunResult(0, "", ""), RunResult(0, "key CANARY-qdrant", "")]
    )
    noted = []
    with pytest.raises(SetupError) as err:
        stack.compose_up(run, tmp_path, note=noted.append)
    assert "***REDACTED***" in noted[0]
    assert "CANARY" not in noted[0] + err.value.evidence.output_tail


def test_the_images_are_built_without_a_build_time_in_them(tmp_path, monkeypatch):
    """It made each build a new image, so every update restarted the search model (#247)."""
    monkeypatch.setenv("BUILDX_NO_DEFAULT_ATTESTATIONS", "0")
    stack.ensure_env_file(tmp_path, token_fn=lambda n: "t")
    run = FakeRun()
    stack.compose_up(run, tmp_path)
    assert run.calls[0]["env"]["BUILDX_NO_DEFAULT_ATTESTATIONS"] == "1"


def test_an_exported_address_never_opens_the_ports(tmp_path, monkeypatch):
    """Compose prefers the shell's value to .env's, so a forgotten export would win."""
    monkeypatch.setenv("EMBEDDINGTON_BIND_ADDRESS", "0.0.0.0")
    monkeypatch.setenv("EMBEDDINGTON_TEST_OTHER", "kept")
    stack.ensure_env_file(tmp_path, token_fn=lambda n: "t")
    run = FakeRun()
    stack.compose_up(run, tmp_path)
    assert run.calls[0]["cmd"][:3] == ["docker", "compose", "up"]
    assert run.calls[0]["env"]["EMBEDDINGTON_BIND_ADDRESS"] == "127.0.0.1"
    assert run.calls[0]["env"]["EMBEDDINGTON_TEST_OTHER"] == "kept"


def test_ensure_env_file_never_overwrites_an_existing_one(tmp_path):
    existing = tmp_path / ".env"
    existing.write_text("ARANGO_ROOT_PASSWORD=old-password\n")
    stack.ensure_env_file(tmp_path, token_fn=lambda n: "new-password")
    assert "old-password" in existing.read_text()


def test_env_file_is_born_0600_via_o_excl(tmp_path, monkeypatch):
    """Pins the creation call itself: a write-then-chmod regression must fail here."""
    import os

    calls = {}
    real_open = os.open

    def spy(path, flags, mode=0o777):
        calls["flags"], calls["mode"] = flags, mode
        return real_open(path, flags, mode)

    monkeypatch.setattr(stack.os, "open", spy)
    stack.ensure_env_file(tmp_path, token_fn=lambda n: "t")
    assert calls["flags"] & os.O_EXCL
    assert calls["mode"] == 0o600


def test_read_password_returns_the_value(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# comment\nARANGO_ROOT_PASSWORD=hunter2\n")
    assert stack.read_password(f) == "hunter2"


@pytest.mark.parametrize(
    "body", ["", "OTHER=1\n", "ARANGO_ROOT_PASSWORD=\n", "ARANGO_ROOT_PASSWORD=change-me\n"]
)
def test_read_password_rejects_unusable_env_as_emb33(tmp_path, body):
    f = tmp_path / ".env"
    f.write_text(body)
    with pytest.raises(errors.SetupError) as exc:
        stack.read_password(f)
    assert exc.value.code == "EMB-33"


def test_read_password_missing_file_is_emb33_with_doesnt_exist_message(tmp_path):
    f = tmp_path / "missing.env"
    with pytest.raises(errors.SetupError) as exc:
        stack.read_password(f)
    assert exc.value.code == "EMB-33"
    assert "doesn't exist" in exc.value.friendly


def _consumer_dir(tmp_path):
    """tmp_path as a consumer dir whose .env holds a usable password; compose_up reads it
    first. A test that wrote its own .env keeps it."""
    env = tmp_path / ".env"
    if not env.exists():
        env.write_text("ARANGO_ROOT_PASSWORD=CANARY-compose-pw\n")
    return tmp_path


def test_compose_up_streams_and_raises_emb31_on_failure(tmp_path):
    ok = FakeRun([RunResult(0, "", "")])
    stack.compose_up(ok, _consumer_dir(tmp_path))
    assert ok.calls[0]["cmd"][:4] == ["docker", "compose", "up", "-d"]
    assert ok.calls[0]["stream"] is True

    bad = FakeRun([RunResult(17, "", "")])
    with pytest.raises(errors.SetupError) as exc:
        stack.compose_up(bad, _consumer_dir(tmp_path))
    assert exc.value.code == "EMB-31"
    # The run log's whereabouts, by URL: the card prints from any folder, not the clone (#175).
    assert (
        "https://github.com/whiffernet/embeddington/blob/main/docs/troubleshooting.md#the-run-log"
        in exc.value.fix
    )


def make_clock(step=5):
    t = {"now": 0}

    def clock():
        return t["now"]

    def sleep(s):
        t["now"] += s

    return clock, sleep


def buffer_console():
    import io

    from rich.console import Console

    return Console(file=io.StringIO(), force_terminal=False, width=100)


def test_wait_for_services_happy_path():
    http = FakeHttp(
        {
            ":6333/collections": (200, '{"result": {}}'),
            ":8529/_api/version": (401, ""),
            ":8100/": (200, "ok"),
        }
    )
    clock, sleep = make_clock()
    stack.wait_for_services(buffer_console(), http, sleep=sleep, clock=clock)  # no raise


def test_wait_for_services_store_timeout_is_emb31():
    http = FakeHttp({":8100/": (200, "ok")})  # stores never answer
    clock, sleep = make_clock()
    with pytest.raises(errors.SetupError) as exc:
        stack.wait_for_services(buffer_console(), http, sleep=sleep, clock=clock, store_timeout=30)
    assert exc.value.code == "EMB-31"


def test_wait_for_services_embed_timeout_is_emb32():
    http = FakeHttp(
        {":6333/collections": (200, '{"result": {}}'), ":8529/_api/version": (401, "")}
    )  # embed never answers
    clock, sleep = make_clock()
    with pytest.raises(errors.SetupError) as exc:
        stack.wait_for_services(
            buffer_console(), http, sleep=sleep, clock=clock, store_timeout=30, embed_timeout=60
        )
    assert exc.value.code == "EMB-32"


def _said(console):
    return [line for line in console.file.getvalue().splitlines() if line.strip()]


def _services_up_at(clock, *, stores=0, embed=0):
    """An http_get for services that start answering at these times."""

    def http_get(url, **_kw):
        late = embed if ":8100" in url else stores
        if clock() < late:
            raise OSError("refused")
        return (401, "") if "8529" in url else (200, "ok")

    return http_get


def test_the_wait_is_said_in_a_log_and_repeated_with_the_time():
    """The app reads the output through a pipe, where a spinner prints nothing (issue 223)."""
    console = buffer_console()
    clock, sleep = make_clock()
    http = _services_up_at(clock, stores=10, embed=110)
    stack.wait_for_services(console, http, sleep=sleep, clock=clock)
    said = _said(console)
    assert said == [
        "Waiting for the databases to start.",
        "Waiting for the search model to load. The first time, it downloads about 2 GB.",
        "Still waiting for the search model: 30s so far.",
        "Still waiting for the search model: 1m 00s so far.",
        "Still waiting for the search model: 1m 30s so far.",
    ]
    assert max(map(len, said)) <= 78  # the app's log doesn't wrap, and a window can be 80 wide


def test_nothing_is_said_when_there_is_nothing_to_wait_for():
    console = buffer_console()
    clock, sleep = make_clock()
    stack.wait_for_services(console, _services_up_at(clock), sleep=sleep, clock=clock)
    assert _said(console) == []


CERT_LINE = (
    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer "
    "certificate (_ssl.c:1011) thrown while requesting HEAD https://huggingface.co/BAAI/bge-m3"
)


class EmbedRuns:
    """A `docker` whose embed container stops and starts again every ``every`` seconds.

    ``logs[n]`` is what run n printed (the last one repeats). Only a question about exactly
    run n's time gets run n's log.
    """

    def __init__(self, clock, logs, *, every=80, already=0):
        self.clock, self.logs, self.every, self.already = clock, logs, every, already
        self.asked = []

    def __call__(self, cmd, *, cwd=None, **_kw):
        self.asked.append(cmd)
        now = int(self.clock()) // self.every
        if cmd[:3] == ["docker", "compose", "ps"]:
            return RunResult(0, "embedid\n", "")
        if cmd[:2] == ["docker", "inspect"]:
            return RunResult(0, f"{self.already + now} run{now}\n", "")
        if cmd[:2] == ["docker", "logs"]:
            since, until = cmd[cmd.index("--since") + 1], cmd[cmd.index("--until") + 1]
            runs = range(int(since[3:]), int(until[3:]))
            return RunResult(0, "", "\n".join(self.logs[min(n, len(self.logs) - 1)] for n in runs))
        if cmd[:2] == ["docker", "info"]:  # memory enough
            return RunResult(0, f"{8 * 2**30}\n", "")
        raise AssertionError(f"unexpected command: {cmd}")


def _wait_for_embed(logs, tmp_path, **kw):
    http = FakeHttp(
        {":6333/collections": (200, '{"result": {}}'), ":8529/_api/version": (401, "")}
    )  # the stores answer, embed never does
    clock, sleep = make_clock()
    docker = EmbedRuns(clock, logs, **kw)
    with pytest.raises(errors.SetupError) as exc:
        stack.wait_for_services(
            buffer_console(), http, sleep=sleep, clock=clock, run=docker, consumer_dir=tmp_path
        )
    return exc.value, clock(), docker


def test_a_network_that_re_signs_https_is_named_within_two_minutes(tmp_path):
    """#222: the installer waited 30 minutes and then blamed a stalled download."""
    err, waited, _docker = _wait_for_embed([f"Traceback\n{CERT_LINE}\nexiting"], tmp_path)
    assert err.code == "EMB-36" and waited <= 120
    assert "certificate" in err.friendly and "model" in err.friendly
    assert "another network" in err.fix and "kept" in err.fix
    assert CERT_LINE in err.evidence.output_tail


def test_a_container_that_keeps_stopping_is_reported_with_its_own_last_words(tmp_path):
    err, waited, _docker = _wait_for_embed(["Traceback\nOSError: no room for the model"], tmp_path)
    assert err.code == "EMB-32" and waited < 10 * 60
    assert "keeps stopping" in err.friendly
    assert "no room for the model" in err.evidence.output_tail


def test_the_installers_own_wait_watches_the_container(monkeypatch, tmp_path):
    """The real wiring, with only docker, the ports and the clock faked."""
    clock, sleep = make_clock()
    http = FakeHttp({":6333/collections": (200, '{"result": {}}'), ":8529/_api/version": (401, "")})
    monkeypatch.setattr(stack.time, "monotonic", clock)
    monkeypatch.setattr(stack.time, "sleep", sleep)
    monkeypatch.setattr(cli.runner, "http_get", http)
    docker = EmbedRuns(clock, [f"Traceback\n{CERT_LINE}"])
    deps = cli._production_deps(tmp_path, types.SimpleNamespace(), docker)
    with pytest.raises(errors.SetupError) as exc:
        deps["wait_for_services"](buffer_console())
    assert exc.value.code == "EMB-36"


def test_certificate_noise_from_a_start_that_got_past_it_is_not_the_reason(tmp_path):
    """With the model already here, a start prints the same lines and goes on; what killed
    this one (no memory left, say) printed nothing."""
    err, _waited, _docker = _wait_for_embed([f"{CERT_LINE}\nretrying\nloaded"], tmp_path)
    assert err.code == "EMB-32"


def test_a_download_that_recovers_after_a_few_stops_is_left_alone(tmp_path):
    """A dropped connection stops the container too; its next run picks the download up."""
    http = FakeHttp({":6333/collections": (200, '{"result": {}}'), ":8529/_api/version": (401, "")})
    clock, sleep = make_clock()

    def answers(url, timeout=5):
        if ":8100/" in url and clock() > 260:  # up during its fourth run
            return 200, "ok"
        return http(url, timeout)

    docker = EmbedRuns(clock, ["ReadTimeout"])
    stack.wait_for_services(
        buffer_console(), answers, sleep=sleep, clock=clock, run=docker, consumer_dir=tmp_path
    )


def test_a_run_that_began_before_this_install_is_not_held_against_it(tmp_path):
    """After changing networks, the run still going is the old network's: judge the next one."""
    err, waited, docker = _wait_for_embed(
        [f"Traceback\n{CERT_LINE}", "OSError: other"], tmp_path, already=7
    )
    assert err.code == "EMB-32" and "other" in err.evidence.output_tail
    asked = [c for c in docker.asked if c[:2] == ["docker", "logs"]]
    assert all(c[c.index("--since") + 1] != "run0" for c in asked)


def test_a_docker_that_cannot_answer_never_stops_the_wait(tmp_path):
    http = FakeHttp({":6333/collections": (200, '{"result": {}}'), ":8529/_api/version": (401, "")})
    clock, sleep = make_clock()
    for docker in (
        lambda *a, **k: RunResult(1, "", "Cannot connect"),
        lambda *a, **k: RunResult(0, "garbage", ""),
        lambda *a, **k: (_ for _ in ()).throw(OSError("gone")),
    ):
        with pytest.raises(errors.SetupError) as exc:
            stack.wait_for_services(
                buffer_console(),
                http,
                sleep=sleep,
                clock=clock,
                embed_timeout=120,
                run=docker,
                consumer_dir=tmp_path,
            )
        assert exc.value.code == "EMB-32" and "stalled" in exc.value.friendly


def test_adaptive_memory_cap_scales_and_clamps():
    from installer import stack

    GB = 2**30
    assert stack.adaptive_memory_cap(2 * GB) == "1G"  # 50% of 2 = 1
    assert stack.adaptive_memory_cap(8 * GB) == "4G"  # 50% of 8 = 4, at ceiling
    assert stack.adaptive_memory_cap(128 * GB) == "4G"  # clamped to ceiling
    assert stack.adaptive_memory_cap(1 * GB) == "1G"  # floor 1
    assert stack.adaptive_memory_cap(0) == "4G"  # unknown -> documented default
    assert stack.adaptive_memory_cap(None) == "4G"


def test_merge_env_keys_adds_only_missing(tmp_path):
    from installer import stack

    env = tmp_path / ".env"
    env.write_text("# header\nARANGO_ROOT_PASSWORD=secret\n")
    added = stack.merge_env_keys(env, {"ARANGO_MEMORY_CAP": "2G", "ARANGO_ROOT_PASSWORD": "NEW"})
    assert added == ["ARANGO_MEMORY_CAP"]  # existing key untouched
    text = env.read_text()
    assert "ARANGO_ROOT_PASSWORD=secret" in text  # user value preserved
    assert "ARANGO_MEMORY_CAP=2G" in text
    # Idempotent: a second merge adds nothing.
    assert stack.merge_env_keys(env, {"ARANGO_MEMORY_CAP": "2G"}) == []


def test_detect_total_ram_uses_sysctl_on_macos(monkeypatch):
    from installer import stack
    from installer.runner import RunResult

    # Force the sysconf path to be unavailable so the sysctl fallback is exercised.
    monkeypatch.setattr(stack.os, "sysconf", lambda name: (_ for _ in ()).throw(ValueError()))
    ram = stack.detect_total_ram_bytes(lambda cmd, **k: RunResult(0, "17179869184\n", ""))
    assert ram == 17179869184


# --- EMB-31 leaves evidence behind (#124) ---------------------------------------

PS_OUT = "NAME      STATUS\nqdrant    Up 3 seconds\narango    Exited (1) 2 seconds ago\n"
LOGS_OUT = "arango  | FATAL cannot allocate memory for the cache\narango  | exiting\n"


def notes():
    """A note sink standing in for runlog.note; returns (sink, collected)."""
    collected = []
    return collected.append, collected


def fail_then_diagnose():
    """compose up fails; the two read-only diagnostics answer."""
    return FakeRun([RunResult(17, "", ""), RunResult(0, PS_OUT, ""), RunResult(0, LOGS_OUT, "")])


def test_compose_failure_journals_service_state_and_container_logs(tmp_path):
    """Today EMB-31 says "the error is in the output just above" — and above is the only
    place it exists. A crash-looping container must leave its tail somewhere we can read."""
    run = fail_then_diagnose()
    note, collected = notes()
    with pytest.raises(errors.SetupError):
        stack.compose_up(run, _consumer_dir(tmp_path), note=note)

    body = "\n".join(collected)
    assert "Exited (1)" in body
    assert "cannot allocate memory" in body


def test_compose_failure_asks_compose_the_two_read_only_questions(tmp_path):
    run = fail_then_diagnose()
    with pytest.raises(errors.SetupError):
        stack.compose_up(run, _consumer_dir(tmp_path), note=lambda _: None)

    issued = [" ".join(c["cmd"]) for c in run.calls]
    assert "docker compose ps" in issued
    assert any(c.startswith("docker compose logs") for c in issued)
    # [CRITIC] `docker compose config` interpolates and prints ARANGO_ROOT_PASSWORD.
    assert not any("config" in c for c in issued), issued


def test_diagnostics_run_in_the_compose_directory(tmp_path):
    run = fail_then_diagnose()
    with pytest.raises(errors.SetupError):
        stack.compose_up(run, _consumer_dir(tmp_path), note=lambda _: None)
    assert run.calls and all(c["cwd"] == tmp_path for c in run.calls)


def test_a_successful_compose_up_asks_nothing_extra(tmp_path):
    run = FakeRun([RunResult(0, "", "")])
    note, collected = notes()
    stack.compose_up(run, _consumer_dir(tmp_path), note=note)
    assert len(run.calls) == 1
    assert collected == []


def test_the_password_never_reaches_the_journal(tmp_path):
    """[CRITIC] The run log is documented as safe to share. That promise must not rest on
    arangod never echoing its own startup arguments."""
    (tmp_path / ".env").write_text("ARANGO_ROOT_PASSWORD=sekrit-token\n")
    leaky = RunResult(0, "arango | starting with --server.password sekrit-token\n", "")
    run = FakeRun([RunResult(17, "", ""), RunResult(0, PS_OUT, ""), leaky])
    note, collected = notes()

    with pytest.raises(errors.SetupError):
        stack.compose_up(run, _consumer_dir(tmp_path), note=note)

    body = "\n".join(collected)
    assert "sekrit-token" not in body
    assert "REDACTED" in body


def test_diagnostics_that_fail_do_not_replace_the_real_error(tmp_path):
    """A daemon that died mid-build answers nothing; EMB-31 must still be what surfaces."""
    run = FakeRun([RunResult(17, "", ""), RunResult(1, "", "cannot connect"), RunResult(1, "", "")])
    with pytest.raises(errors.SetupError) as exc:
        stack.compose_up(run, _consumer_dir(tmp_path), note=lambda _: None)
    assert exc.value.code == "EMB-31"


def test_note_is_optional(tmp_path):
    """stack.py must stay usable without the journal — and without importing it."""
    run = fail_then_diagnose()
    with pytest.raises(errors.SetupError) as exc:
        stack.compose_up(run, _consumer_dir(tmp_path))
    assert exc.value.code == "EMB-31"


def test_an_exported_password_is_redacted_even_when_the_file_differs(monkeypatch, tmp_path):
    """[CRITIC] Regression for a hole found by running this against a real failing
    container: while the compose file interpolated the password, `docker compose` resolved
    ${VAR} from the SHELL ENVIRONMENT before .env, so a store created then holds the
    exported value, not consumer/.env's, and keeps it (issue 193). Redacting just the file
    misses the value at risk."""
    (tmp_path / ".env").write_text("ARANGO_ROOT_PASSWORD=file-value\n")
    monkeypatch.setenv("ARANGO_ROOT_PASSWORD", "exported-value")
    leaky = RunResult(0, "arango | started with --server.password exported-value\n", "")
    run = FakeRun([RunResult(17, "", ""), RunResult(0, PS_OUT, ""), leaky])
    note, collected = notes()

    with pytest.raises(errors.SetupError):
        stack.compose_up(run, _consumer_dir(tmp_path), note=note)

    body = "\n".join(collected)
    assert "exported-value" not in body
    assert "REDACTED" in body


def test_both_password_sources_are_collected(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("ARANGO_ROOT_PASSWORD=file-value\n")
    monkeypatch.setenv("ARANGO_ROOT_PASSWORD", "exported-value")
    assert set(stack._known_passwords(tmp_path)) == {"file-value", "exported-value"}


def test_missing_sources_yield_no_secrets_and_no_crash(tmp_path):
    assert stack._known_passwords(tmp_path, env={}) == []


# --- compose_up refuses to run without a usable password (issue 193) --------------------
# The compose file takes the password from .env through env_file, which has no fail-fast
# of its own: an empty value would create a store whose root password is empty. Every
# installer path that brings the stack up goes through compose_up, so it checks first.


@pytest.mark.parametrize(
    "body",
    [
        None,
        "",
        "ARANGO_MEMORY_CAP=2G\n",
        "ARANGO_ROOT_PASSWORD=\n",
        "ARANGO_ROOT_PASSWORD=change-me\n",
    ],
)
def test_compose_up_without_a_usable_password_is_emb33_and_runs_nothing(tmp_path, body):
    if body is not None:
        (tmp_path / ".env").write_text(body)
    run = FakeRun()
    with pytest.raises(errors.SetupError) as exc:
        stack.compose_up(run, tmp_path)
    assert exc.value.code == "EMB-33"
    assert run.calls == []


def test_an_exported_password_does_not_stand_in_for_an_empty_file(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("ARANGO_ROOT_PASSWORD=\n")
    monkeypatch.setenv("ARANGO_ROOT_PASSWORD", "CANARY-exported-value")
    run = FakeRun()
    with pytest.raises(errors.SetupError) as exc:
        stack.compose_up(run, tmp_path)
    assert exc.value.code == "EMB-33" and run.calls == []
    assert "CANARY" not in exc.value.friendly + exc.value.fix


def test_read_password_says_when_the_file_is_not_text(tmp_path):
    """Its password may be the only copy, so the fix must never be to delete the file."""
    env = tmp_path / ".env"
    env.write_bytes(b"# caf\xe9\nARANGO_ROOT_PASSWORD=x\n")
    with pytest.raises(SetupError) as exc:
        stack.read_password(env)
    assert exc.value.code == "EMB-33"
    assert "UTF-8" in exc.value.friendly and "doesn't exist" not in exc.value.friendly
    assert "Don't delete it" in exc.value.fix


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_read_password_says_when_this_user_may_not_read_the_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ARANGO_ROOT_PASSWORD=x\n")
    env.chmod(0)
    with pytest.raises(SetupError) as exc:
        stack.read_password(env)
    assert "PermissionError" in exc.value.friendly
    assert "doesn't exist" not in exc.value.friendly and "Don't delete it" in exc.value.fix
