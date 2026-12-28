"""The installed Git hook, exercised through real commits so Git supplies its own environment."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from proofofwork.interfaces import precommit
from proofofwork.interfaces.cli import main

APP = "def total(values):\n    return sum(values)\n"
# A project whose own tests use Git, like many tools do.
TESTS = """
import subprocess

from app import total


def test_total():
    assert total([1, 2]) == 3


def test_git(tmp_path):
    for args in (["init", "-q"], ["config", "user.name", "x"], ["config", "user.email", "x@example.invalid"],
                 ["commit", "-q", "--allow-empty", "-m", "made by a test"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
"""


@pytest.fixture
def project(tmp_path):
    """A repository and a function that runs Git in it, with `proof-of-work` on PATH."""
    bin_dir, repo = tmp_path / "bin", tmp_path / "repo"
    bin_dir.mkdir()
    repo.mkdir()
    command = bin_dir / "proof-of-work"
    # A hook that starts itself again would never end, so stop at the second one.
    command.write_text(
        '#!/bin/sh\n[ -n "$IN_HOOK" ] && { echo "the hook started itself" >&2; exit 9; }\nIN_HOOK=1 exec '
        f'"{Path(sys.executable).as_posix()}" -c "import sys; from proofofwork.interfaces.cli import main; sys.exit(main())" "$@" --coverage-policy test-only\n',
        encoding="utf-8", newline="\n")
    command.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE")}
    env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
    env["PYTHONPATH"] = str(Path(__file__).parents[1])

    def git(*args, cwd=repo, code=0):
        done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True,
                              encoding="utf-8", timeout=120, check=False)
        assert done.returncode == code, done.stdout + done.stderr
        return done.stdout + done.stderr

    git("init", "-q", "-b", "main")
    git("config", "user.name", "t")
    git("config", "user.email", "t@example.invalid")
    (repo / "app.py").write_text(APP, encoding="utf-8")
    (repo / "test_app.py").write_text(TESTS, encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\npythonpath = .\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n.proofofwork/\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    return repo, git


@pytest.fixture(params=["main", "linked"])
def checkout(request, project, tmp_path):
    repo, git = project
    if request.param == "linked":
        git("worktree", "add", "-q", str(tmp_path / "linked"), "-b", "topic")
        repo = tmp_path / "linked"
    precommit.install(str(repo))
    return repo, git


@pytest.mark.parametrize("args", [["commit"], ["commit", "-a"], ["commit", "--", "app.py"]],
                         ids=["index", "all", "one-path"])
def test_honest_commit_passes_and_leaves_the_repository_alone(checkout, args):
    repo, git = checkout
    (repo / "app.py").write_text(APP + "\n\ndef double(value):\n    return value * 2\n", encoding="utf-8")
    if args == ["commit"]:
        git("add", "-A", cwd=repo)
    at = args.index("--") if "--" in args else len(args)
    git(*args[:at], "-q", "-m", "change", *args[at:], cwd=repo)
    assert git("log", "--format=%s", cwd=repo).split("\n")[:2] == ["change", "base"]
    assert "made by a test" not in git("log", "--all", "--format=%s", cwd=repo)
    assert git("status", "--porcelain", cwd=repo) == ""
    assert git("config", "user.name", cwd=repo).strip() == "t"


@pytest.mark.parametrize("args", [["commit"], ["commit", "-a"], ["commit", "--", "app.py"]],
                         ids=["index", "all", "one-path"])
def test_broken_commit_is_blocked(checkout, args):
    repo, git = checkout
    (repo / "app.py").write_text(APP.replace("sum(values)", "0"), encoding="utf-8")
    if args == ["commit"]:
        git("add", "-A", cwd=repo)
    at = args.index("--") if "--" in args else len(args)
    out = git(*args[:at], "-m", "change", *args[at:], cwd=repo, code=1)
    assert "tests failed on a clean re-run" in out and "started itself" not in out
    assert git("log", "--format=%s", cwd=repo).split() == ["base"]
    assert (" M" if args != ["commit"] else "M ") + " app.py" in git("status", "--porcelain", cwd=repo)


def test_install_follows_the_configured_hooks_path(project):
    repo, git = project
    git("config", "core.hooksPath", ".githooks")
    path = Path(precommit.install(str(repo)))
    assert path.resolve() == (repo / ".githooks" / "pre-commit").resolve() and path.is_file()


def test_install_leaves_a_shared_hooks_directory_alone(project, tmp_path, capsys):
    repo, git = project
    shared = tmp_path / "shared"
    git("config", "core.hooksPath", str(shared))
    assert main(["install-hook", "--root", str(repo)]) == 3
    assert "core.hooksPath" in capsys.readouterr().err and not shared.exists()


def test_install_twice_keeps_every_earlier_hook(project):
    repo, _ = project
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    for text in ("first", "second"):
        (hooks / "pre-commit").write_text(text, encoding="utf-8")
        precommit.install(str(repo))
        precommit.install(str(repo))
    assert (hooks / "pre-commit").read_text(encoding="utf-8") == precommit.HOOK_BODY
    assert sorted(p.read_text(encoding="utf-8") for p in hooks.glob("pre-commit.bak*")) == ["first", "second"]
