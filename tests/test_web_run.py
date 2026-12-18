"""The browser launcher runs exactly the selected course task in ttyd."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def _launch(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    src = Path(__file__).resolve().parents[1] / "src"
    return subprocess.run(
        [sys.executable, "-m", "hashpass", "web-run", *args],
        capture_output=True, text=True, check=False,
        env={**os.environ, "PYTHONPATH": str(src), "PATH": str(tmp_path),
             "HASHPASS_HOME": str(tmp_path / "home")},
    )


@pytest.mark.tier1
def test_web_run_starts_fixed_task_in_local_writable_terminal(tmp_path):
    ttyd = tmp_path / "ttyd"
    ttyd.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                    "assert os.environ.get('HASHPASS_NO_PORT_PREVIEW') == '1'\nprint(json.dumps(sys.argv[1:]))\n")
    ttyd.chmod(0o755)
    result = _launch(tmp_path, "3", "--port", "8765")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        "-i", "127.0.0.1", "-p", "8765", "-W", "-O", "-m", "1", "-s", "SIGINT",
        "--", sys.executable, "-m", "hashpass", "--no-update", "run", "3",
    ]


@pytest.mark.tier1
def test_web_run_explains_missing_ttyd(tmp_path):
    result = _launch(tmp_path, "1")
    assert result.returncode == 1
    assert "Установите ttyd" in result.stderr


@pytest.mark.tier1
@pytest.mark.parametrize("args", [("bash",), ("1", "--port", "65536"), ("1", "--port", "-1")])
def test_web_run_rejects_invalid_task_or_port(tmp_path, args):
    result = _launch(tmp_path, *args)
    assert result.returncode != 0
    assert "номер задания" in result.stderr or "1–65535" in result.stderr
