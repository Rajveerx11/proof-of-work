"""The installed Git hook, exercised through real commits so Git supplies its own environment."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from proofofwork import engine
from proofofwork.core.gitdiff import _git
from proofofwork.interfaces import precommit
from proofofwork.interfaces.cli import main

APP = "def total(values):\n    return sum(values)\n"
# A project whose own tests use Git, like many tools do.
TESTS = """
import os
import subprocess

from app import total


def test_total():
    assert total([1, 2]) == 3


def test_tracked_files():
    tracked = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True).stdout.split()
    assert "app.py" in tracked and not [name for name in tracked if "forbidden" in name]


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
    assert "tests failed on a clean re-run: test_app.py::test_total\n" in out
    assert git("log", "--format=%s", cwd=repo).split() == ["base"]
    assert (" M" if args != ["commit"] else "M ") + " app.py" in git("status", "--porcelain", cwd=repo)


@pytest.mark.parametrize("args", [["commit"], ["commit", "-a"]], ids=["index", "all"])
def test_tests_see_the_tracked_files_of_the_commit(checkout, args):
    repo, git = checkout
    (repo / "forbidden.txt").write_text("x", encoding="utf-8")
    git("add", "forbidden.txt", cwd=repo)
    git(*args, "-m", "change", cwd=repo, code=1)
    git("reset", "-q", cwd=repo)
    (repo / "app.py").write_text(APP + "\n\nLIMIT = 3\n", encoding="utf-8")
    git("commit", "-q", "-a", "-m", "change", cwd=repo)


def test_a_file_only_marked_for_adding_is_not_in_the_candidate(checkout):
    repo, git = checkout
    (repo / "test_app.py").write_text(TESTS + """

def test_a_changed_app_needs_a_changelog():
    git = ["git", "diff", "--cached", "--name-only", "HEAD"]
    staged = subprocess.run(git, capture_output=True, text=True, check=True).stdout.split()
    assert "app.py" not in staged or "changelog.txt" in staged
    assert "changelog.txt" in staged or not os.path.exists("changelog.txt")
""", encoding="utf-8")
    git("add", "test_app.py", cwd=repo)
    git("commit", "-q", "-m", "tests", cwd=repo)
    (repo / "app.py").write_text(APP + "\n\nLIMIT = 3\n", encoding="utf-8")
    (repo / "changelog.txt").write_text("", encoding="utf-8")
    git("add", "app.py", cwd=repo)
    git("add", "-N", "changelog.txt", cwd=repo)
    git("commit", "-m", "change", cwd=repo, code=1)
    git("add", "changelog.txt", cwd=repo)
    git("commit", "-q", "-m", "change", cwd=repo)


@pytest.mark.parametrize("mode", ["staged", "base"])
def test_only_the_checked_directory_of_a_monorepo_is_tested(tmp_path, project, mode):
    repo, git = project
    service = repo / "service"
    service.mkdir()
    for name in ("app.py", "test_app.py", "pytest.ini"):
        (service / name).write_bytes((repo / name).read_bytes())
    (repo / "pytest.ini").write_text("[pytest]\npythonpath = .\ntestpaths = test_app.py\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "service")
    (service / "app.py").write_text(APP.replace("sum(values)", "0"), encoding="utf-8")
    git("add", "-A")
    if mode == "staged":
        assert main(["check", "--root", str(service), "--staged", "--coverage-policy", "test-only"]) == 1
        (service / "app.py").write_text(APP + "\n\nLIMIT = 3\n", encoding="utf-8")
        git("add", "-A")
        assert main(["check", "--root", str(service), "--staged", "--coverage-policy", "test-only"]) == 0
    else:
        git("commit", "-q", "-m", "broken")
        assert engine._measure_base(str(service), git("rev-parse", "HEAD").strip(), {"python"}).passed is False
        assert engine._measure_base(str(service), git("rev-parse", "HEAD~1").strip(), {"python"}).passed is True


def test_a_linked_directory_is_not_a_root(tmp_path, project):
    repo, git = project
    (repo / "service").mkdir()
    (repo / "service/app.py").write_text(APP, encoding="utf-8")
    (repo / "active").symlink_to("service", target_is_directory=True)
    git("add", "-A")
    git("commit", "-q", "-m", "service")
    with pytest.raises(ValueError, match="use the real directory"):
        engine._project_directory(str(repo / "active"))
    (tmp_path / "indirect").symlink_to(repo / "active", target_is_directory=True)
    with pytest.raises(ValueError, match="use the real directory"):
        engine._project_directory(str(tmp_path / "indirect"))
    # A link from outside the repository always leads to the same place.
    (tmp_path / ".git").mkdir()  # an unrelated repository around it
    (tmp_path / "shortcut").symlink_to(repo / "service", target_is_directory=True)
    assert engine._project_directory(str(tmp_path / "shortcut")) == "service/"
    if os.name != "nt":  # there, `name/..` never looks at the link
        assert engine._project_directory(os.path.join(tmp_path, "shortcut", "..")) == ""
        with pytest.raises(ValueError, match="use the real directory"):
            engine._project_directory(os.path.join(tmp_path, "indirect", "..", "service"))
    assert engine._project_directory(str(repo)) == ""


def test_a_link_that_is_only_staged_is_not_a_root(project):
    repo, git = project
    (repo / "alt").mkdir()
    (repo / "alt/app.py").write_text(APP, encoding="utf-8")
    (repo / "service").symlink_to("alt", target_is_directory=True)
    git("add", "-A")
    (repo / "service").unlink()
    (repo / "service").mkdir()
    with (pytest.raises(ValueError, match="service is a link in the commit"),
          engine._snapshot(str(repo / "service"), "HEAD", set(), staged=True)):
        pass


def test_snapshots_have_the_path_that_git_reports(project, tmp_path, monkeypatch):
    repo, _ = project
    (tmp_path / "real").mkdir()
    (tmp_path / "temporary").symlink_to("real", target_is_directory=True)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temporary"))
    with engine._snapshot(str(repo), "HEAD", set(), staged=True) as (snapshot, _):
        top = _git(snapshot, "rev-parse", "--show-toplevel").strip()
        assert os.path.normpath(top) == os.path.normpath(snapshot)


def test_a_repository_named_like_a_snapshot_is_still_the_callers(project, tmp_path):
    repo, git = project
    moved = repo.rename(tmp_path / "proofofwork-snapshot-mine")
    precommit.install(str(moved))
    (moved / "app.py").write_text(APP.replace("sum(values)", "0"), encoding="utf-8")
    git("commit", "-a", "-m", "change", cwd=moved, code=1)


def test_a_repository_chosen_by_both_variables_is_checked(project, tmp_path, monkeypatch):
    repo, _ = project
    (repo / ".git").rename(tmp_path / "store")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    assert main(["check", "--root", str(repo), "--base", "HEAD", "--no-tests"]) == 0


def test_install_makes_an_ignored_hook_run_again(project, tmp_path):
    repo, _ = project
    path = Path(precommit.install(str(repo)))
    path.chmod(0o644)
    assert precommit.install(str(repo)) == str(path)
    assert os.name == "nt" or os.access(path, os.X_OK)
    other = tmp_path / "other"
    other.write_text(precommit.HOOK_BODY, encoding="utf-8", newline="\n")
    path.unlink()
    path.symlink_to(other)
    precommit.install(str(repo))
    assert not path.is_symlink() and (os.name == "nt" or os.access(path, os.X_OK))
    assert os.name == "nt" or not os.access(other, os.X_OK)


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


def test_a_failed_install_keeps_the_working_hook(project, monkeypatch):
    repo, _ = project
    hook = repo / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n# mine\n", encoding="utf-8")

    def full(path, target):
        raise OSError("no space left")

    monkeypatch.setattr(Path, "replace", full)
    with pytest.raises(OSError, match="no space"):
        precommit.install(str(repo))
    monkeypatch.undo()
    assert "mine" in hook.read_text(encoding="utf-8")
    assert not [name for name in os.listdir(hook.parent) if name.startswith("pre-commit.") and name != "pre-commit.sample"]
    monkeypatch.setattr(Path, "read_bytes", lambda path: (_ for _ in ()).throw(PermissionError()))
    precommit.install(str(repo))
    assert hook.read_text(encoding="utf-8") == precommit.HOOK_BODY
    assert "mine" in hook.with_name("pre-commit.bak").read_text(encoding="utf-8")
