"""Exercise the Git hook grader against real commits in a disposable repository."""
import subprocess
from pathlib import Path

import pytest

_TASK = Path(__file__).resolve().parents[2] / "content" / "tasks" / "git-hooks"


@pytest.mark.parametrize(("body", "accepted"), [
    ('if git diff --cached | grep -qi "password="; then exit 1; fi', True),
    ('if git diff --cached | grep -q "password="; then exit 1; fi', False),
    ("exit 1", False),
    ("exit 0", False),
])
def test_pre_commit_after_student_staged_a_password(tmp_path, body, accepted):
    repo = tmp_path / "api"
    subprocess.run(["sh", _TASK / "data/mkrepo.sh", _TASK / "data", repo], check=True)
    (repo / "test.txt").write_text("password=123\n")
    subprocess.run(["git", "add", "test.txt"], cwd=repo, check=True)
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text(f"#!/bin/sh\n{body}\n")
    hook.chmod(0o755)

    result = subprocess.run(["sh", _TASK / "hp/hooks", "pre-commit"], cwd=repo, check=False)
    assert (result.returncode == 0) is accepted
