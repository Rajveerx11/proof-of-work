"""The installed Git hook must keep the project's tests away from the repository that is being committed to."""
from __future__ import annotations

import os
import subprocess
import sys

from proofofwork.core.sandbox.local import LocalSandbox

PROJECT_TEST = '''\
import subprocess


def test_commits_in_its_own_repository(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "file").write_text("1")
    git("add", "file")
    git("commit", "-q", "--no-verify", "-m", "made by a test")
    assert (tmp_path / ".git").is_dir()
'''


def test_hook_in_a_linked_worktree_keeps_test_commits_out_of_the_repository(tmp_path):
    # Leave out the variables of a hook that may be running this suite.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    main, linked = tmp_path / "main", tmp_path / "linked"

    def git(cwd, *args, check=True):
        return subprocess.run(["git", "-c", "user.name=f", "-c", "user.email=f@example.invalid", *args], cwd=cwd,
                              env=env, check=check, capture_output=True, text=True, encoding="utf-8", timeout=120)

    git(tmp_path, "init", "-q", "-b", "main", str(main))
    (main / ".gitignore").write_text(".proofofwork/\n__pycache__/\n.coverage\n.pytest_cache/\n")
    (main / "test_project.py").write_text(PROJECT_TEST)
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "base")
    hook = main / ".git" / "hooks" / "pre-commit"
    python = sys.executable.replace(os.sep, "/")
    hook.write_text(f'#!/bin/sh\nexec "{python}" -m proofofwork.interfaces.cli check --staged\n', newline="\n")
    hook.chmod(0o755)
    git(main, "worktree", "add", "-q", "-b", "linked", str(linked))
    (linked / "test_project.py").write_text(PROJECT_TEST + "\n# reviewed\n")
    git(linked, "add", "-A")

    commit = git(linked, "commit", "-q", "-m", "my change", check=False)

    assert git(linked, "log", "--format=%s").stdout.split("\n")[:-1] == ["my change", "base"], commit.stderr
    assert commit.returncode == 0, commit.stdout + commit.stderr


def test_commands_keep_the_environment_except_for_the_repository_variables(tmp_path, monkeypatch):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.setenv(name, "elsewhere")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "kept")
    show = "import os; print(sorted(k for k in os.environ if k.startswith('GIT_') and os.environ[k] in ('elsewhere', 'kept')))"

    assert LocalSandbox().run([sys.executable, "-c", show], cwd=str(tmp_path)).stdout.strip() == "['GIT_AUTHOR_NAME']"
    given = LocalSandbox().run([sys.executable, "-c", show], cwd=str(tmp_path), env={"GIT_DIR": "elsewhere"})
    assert given.stdout.strip() == "['GIT_AUTHOR_NAME', 'GIT_DIR']"
