"""Tier1: student CLI dispatch routing (each sub-command reaches the right cli function)."""
import pytest

from hashpass import student_cli


@pytest.fixture
def fake_env(monkeypatch) -> None:
    monkeypatch.setattr(student_cli.cli, "build_env", lambda *_a, **_k: "ENV")


@pytest.mark.tier1
@pytest.mark.usefixtures("fake_env")
def test_no_subcommand_calls_pool_home(monkeypatch):
    seen = {}
    monkeypatch.setattr(student_cli.cli, "cmd_pool_home",
                        lambda env: seen.update(env=env) or 0)
    assert student_cli.main([]) == 0
    assert seen["env"] == "ENV"


@pytest.mark.tier1
@pytest.mark.usefixtures("fake_env")
def test_run_calls_pool_run(monkeypatch):
    seen = {}
    monkeypatch.setattr(student_cli.cli, "cmd_pool_run",
                        lambda _env, arg, *_a: seen.update(arg=arg) or 0)
    assert student_cli.main(["run", "3"]) == 0
    assert seen["arg"] == "3"


@pytest.mark.tier1
@pytest.mark.usefixtures("fake_env")
def test_register_login_pull_dispatch(monkeypatch):
    calls = []
    monkeypatch.setattr(student_cli.cli, "cmd_register",
                        lambda _env, pool=None: calls.append(("reg", pool)) or 0)
    monkeypatch.setattr(student_cli.cli, "cmd_pool_login",
                        lambda _env, pool=None: calls.append(("login", pool)) or 0)
    monkeypatch.setattr(student_cli.cli, "cmd_pool_pull",
                        lambda _env: calls.append(("pull",)) or 0)
    assert student_cli.main(["register", "--pool", "http://p"]) == 0
    assert student_cli.main(["login"]) == 0
    assert student_cli.main(["pull"]) == 0
    assert calls == [("reg", None), ("login", None), ("pull",)]


@pytest.mark.tier1
@pytest.mark.usefixtures("fake_env")
def test_config_pool_dispatch(monkeypatch):
    monkeypatch.setattr(student_cli.cli, "cmd_config_pool", lambda _env: 0)
    assert student_cli.main(["config", "pool"]) == 0
    with pytest.raises(SystemExit):
        student_cli.main(["config", "pool", "1.2.3.4:8080"])


@pytest.mark.tier1
@pytest.mark.usefixtures("fake_env")
def test_logout_dispatch(monkeypatch):
    calls = []
    monkeypatch.setattr(student_cli.cli, "cmd_logout",
                        lambda _env, pool=None: calls.append(pool) or 0)
    assert student_cli.main(["logout", "--pool", "http://p"]) == 0
    assert student_cli.main(["logout"]) == 0
    assert calls == [None, None]


@pytest.mark.tier1
def test_unknown_command_exits_nonzero():
    with pytest.raises(SystemExit) as exc:
        student_cli.main(["frobnicate"])
    assert exc.value.code != 0
