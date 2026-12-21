"""Tier1: student CLI dispatch routing (each sub-command reaches the right cli function)."""
import os
from typing import Never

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
                        lambda _env, arg, *_a, **_kw: seen.update(arg=arg) or 0)
    assert student_cli.main(["run", "3"]) == 0
    assert seen["arg"] == "3"


@pytest.mark.tier1
@pytest.mark.usefixtures("fake_env")
def test_unstricked_runs_the_task_without_its_ports_opened(monkeypatch):
    # 2026-12-21: `run <task> --unstricked` -- without the task's `ports` opened on this computer.
    # The same switch as a web console's: the run itself sees one condition, not two.
    monkeypatch.delenv("HASHPASS_NO_PORTS", raising=False)
    seen = {}

    def pool_run(_env: object, _arg: str, *_a: object, **_kw: object) -> int:
        seen["unstricked"] = os.environ.get("HASHPASS_NO_PORTS")
        return 0

    monkeypatch.setattr(student_cli.cli, "cmd_pool_run", pool_run)
    assert student_cli.main(["run", "3"]) == 0
    assert seen["unstricked"] is None
    assert student_cli.main(["run", "3", "--unstricked"]) == 0
    assert seen["unstricked"] == "1"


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


@pytest.mark.tier1
def test_version_identifies_installed_revision(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(student_cli.version, "__file__", str(tmp_path / "site-packages/hashpass/version.py"))
    for revision in ("1234567890ab" + "0" * 28, "abcdef124567" + "0" * 28):
        monkeypatch.setattr(student_cli.version, "installed_commit", lambda rev=revision: rev)
        with pytest.raises(SystemExit) as exc:
            student_cli.main(["--version"])
        assert exc.value.code == 0
        assert revision[:12] in capsys.readouterr().out


@pytest.mark.tier1
def test_version_identifies_source_checkout_from_another_directory(monkeypatch, tmp_path, capsys):
    import subprocess  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    repo = Path(student_cli.version.__file__).resolve().parents[2]
    if not (repo / ".git").exists():
        pytest.skip("requires a Git checkout")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        student_cli.main(["--version"])
    assert exc.value.code == 0
    assert revision[:12] in capsys.readouterr().out


@pytest.mark.tier1
def test_version_identifies_offline_archive_without_pip_source(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(student_cli.version, "__file__", str(tmp_path / "site-packages/hashpass/version.py"))
    monkeypatch.setattr(student_cli.version, "installed_commit", lambda: None)
    monkeypatch.setattr(student_cli.version, "_ARCHIVE_COMMIT", "fedcba654321" + "0" * 28, raising=False)
    with pytest.raises(SystemExit) as exc:
        student_cli.main(["--version"])
    assert exc.value.code == 0
    assert "fedcba654321" in capsys.readouterr().out


@pytest.mark.tier1
@pytest.mark.parametrize("flag", ["--web-terminal", "-web-terminal"])
def test_course_server_elevates_before_opening_the_pool(monkeypatch, tmp_path, flag):
    cli = student_cli.cli
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    monkeypatch.setenv("HASHPASS_HOME", str(tmp_path))
    monkeypatch.setenv("HASHPASS_REGISTRY", "https://127.0.0.1:8443")
    monkeypatch.setattr(cli, "cmd_serve", lambda *_a, **_kw: pytest.fail("unprivileged server started"))
    seen = []

    def denied(command, argv) -> Never:
        seen.extend(argv)
        raise PermissionError(command)

    monkeypatch.setattr(cli.os, "execvp", denied)
    args = ["--no-update", "serve", flag, "--port", "8443", "--tls-cert", "cert.pem", "--tls-key", "key.pem"]
    assert student_cli.main(args) == 1
    assert seen[:2] == ["sudo", "-H"]
    boundary = seen.index("--")
    assert f"HASHPASS_HOME={tmp_path}" in seen[2:boundary]
    assert "HASHPASS_REGISTRY=https://127.0.0.1:8443" in seen[2:boundary]
    assert seen[boundary + 1:] == [cli.sys.executable, "-m", "hashpass", *args]


@pytest.mark.tier1
@pytest.mark.parametrize(("uid", "flags"), [(0, ["--web-terminal"]), (1000, [])])
def test_serve_without_elevation(monkeypatch, tmp_path, uid, flags):
    monkeypatch.setattr(student_cli.cli.os, "geteuid", lambda: uid)
    monkeypatch.setenv("HASHPASS_HOME", str(tmp_path))
    monkeypatch.setattr(student_cli.cli, "cmd_serve", lambda *_a, **kw: int(kw["web_terminal"]))
    assert student_cli.main(["--no-update", "serve", *flags]) == int(bool(flags))
