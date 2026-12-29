"""Resource and completeness regressions for real Git and execution trees."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import test_neura_gitdiff as git_fixtures
from test_neura_integration import invoke

from proofofwork import engine
from proofofwork.core import gitdiff, runner

repo = git_fixtures.repo


def git(root, *args):
    return gitdiff._git(str(root), *args)


@pytest.mark.parametrize(("name", "limit", "reason"), [
    ("_MAX_BYTES", 4096, "bytes"), ("_MAX_LINES", 100, "lines"), ("_MAX_FILES", 1, "files"),
    ("_COLLECTION_SECONDS", 0, "seconds"),
])
@pytest.mark.parametrize("staged", [True, False])
def test_incomplete_collection_is_tool_error(repo, capsys, monkeypatch, name, limit, reason, staged):
    (repo / "tracked.py").write_bytes(b"value = 2\n")
    (repo / "more.txt").write_bytes(b"x\n" * 3000)
    if staged:
        git(repo, "add", "-A")
    monkeypatch.setattr(gitdiff, name, limit)
    code, result = invoke(repo, capsys, "--staged" if staged else "--include-untracked")
    assert code == 3 and not result["passed"] and not result["tests"]["ran"]
    assert reason in result["tool_error"] and "split" in result["tool_error"]


def test_repeated_lines_in_untracked_replacement(repo, capsys):
    path = repo / "tracked.py"
    path.write_bytes(b"x\n" * 5000)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "repeated")
    git(repo, "rm", "--cached", "tracked.py")
    path.write_bytes(b"x\n" * 5000 + b"changed\n")
    code, result = invoke(repo, capsys, "--include-untracked")
    assert code == 3 and "stage" in result["tool_error"]


@pytest.mark.parametrize("stream", ["stdout", "stderr", "silent"])
def test_git_stops_and_reaps_child(repo, monkeypatch, stream):
    command = "import sys,time; "
    if stream != "silent":
        command += f"sys.{stream}.buffer.write(b'x' * 500000); "
    command += "time.sleep(2)"
    started = []
    popen = subprocess.Popen

    def launch(argv, **kwargs):
        child = popen([sys.executable, "-c", command], **kwargs)
        started.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(gitdiff, "_MAX_BYTES", 4096)
    monkeypatch.setattr(gitdiff, "_GIT_SECONDS", 1)
    with pytest.raises(gitdiff.GitError, match="seconds" if stream == "silent" else "bytes"):
        git(repo, "status")
    assert started[0].returncode not in (None, 0)


@pytest.mark.parametrize("cut", ["before_hunk", "last_line"])
def test_truncated_successful_patch_is_not_evidence(repo, capsys, monkeypatch, cut):
    (repo / "tracked.py").write_bytes(b"value = 2\nvalue += 1\n")
    original = gitdiff._git

    def truncated(root, *args):
        output = original(root, *args)
        if gitdiff._FULL_CONTEXT not in args:
            return output
        if cut == "before_hunk":
            return output.partition("@@ ")[0]
        return output.rsplit("\n", 2)[0] + "\n"

    monkeypatch.setattr(gitdiff, "_git", truncated)
    code, result = invoke(repo, capsys)
    assert code == 3 and "incomplete" in result["tool_error"]


@pytest.fixture
def packages(repo):
    (repo / ".gitignore").write_text("node_modules/\n")
    (repo / "app.js").write_text("const value = 1;\n")
    git(repo, "add", "-A")
    packages = repo / "node_modules"
    packages.mkdir()
    (packages / "a.js").write_bytes(b"a" * 512)
    (packages / "b.js").write_bytes(b"b" * 512)
    return packages


@pytest.mark.parametrize(("name", "limit", "reason"), [
    ("_DEPENDENCY_BYTES", 1000, "bytes"), ("_DEPENDENCY_FILES", 1, "files"),
    ("_PREPARATION_SECONDS", 0, "seconds"),
])
def test_dependency_limit_stops_execution(repo, packages, capsys, monkeypatch, name, limit, reason):
    monkeypatch.setattr(engine, name, limit)
    before = git(repo, "worktree", "list", "--porcelain")
    code, result = invoke(repo, capsys, "--staged")
    assert code == 3 and not result["tests"]["ran"]
    assert reason in result["tool_error"]
    assert before == git(repo, "worktree", "list", "--porcelain")


@pytest.mark.parametrize("staged", [True, False])
def test_snapshot_size_checked_before_checkout(repo, monkeypatch, capsys, staged):
    (repo / "tracked.py").write_text("value = 2\n")
    git(repo, "add", "-A")
    monkeypatch.setattr(engine, "_SNAPSHOT_BYTES", 8)
    original = gitdiff._git
    calls = []

    def trace(root, *args):
        calls.append(args)
        return original(root, *args)

    monkeypatch.setattr(gitdiff, "_git", trace)
    code, result = invoke(repo, capsys, "--staged" if staged else "--measure-base-coverage")
    assert code == 3 and "bytes" in result["tool_error"]
    assert not any(call[:2] == ("worktree", "add") for call in calls)


def test_skipped_index_file_blocks_snapshot(repo, monkeypatch, capsys):
    original = gitdiff._git

    def skip(root, *args):
        if args[0] == "checkout-index":  # Git leaves out files with this flag and still succeeds
            original(root, "update-index", "--skip-worktree", "tracked.py")
        return original(root, *args)

    monkeypatch.setattr(gitdiff, "_git", skip)
    code, result = invoke(repo, capsys, "--staged")
    assert code == 3 and "tracked.py" in result["tool_error"]


def test_snapshot_has_the_committed_files_that_the_worktree_skips(repo):
    git(repo, "update-index", "--skip-worktree", "tracked.py")
    (repo / "tracked.py").unlink()
    with engine._snapshot(str(repo), "HEAD", set(), staged=True) as (snapshot, _):
        assert (Path(snapshot) / "tracked.py").read_text() == "value = 1\n"


def special_file(path):
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(path.parent)], check=True)
    else:
        os.mkfifo(path)


@pytest.mark.parametrize("problem", ["escape", "dangling", "unreadable", "special"])
def test_incomplete_dependencies_are_tool_errors(repo, packages, monkeypatch, capsys, problem):
    if problem == "special":
        special_file(packages / "pipe")
    elif problem == "unreadable":
        original = os.scandir

        def denied(path):
            if not isinstance(path, int) and Path(path) == packages:
                raise PermissionError("cannot read installed packages")
            return original(path)

        monkeypatch.setattr(os, "scandir", denied)
    else:
        (packages / "link").symlink_to("../app.js" if problem == "escape" else "missing")
    monkeypatch.setattr(runner, "run_tests", lambda *a, **kw: pytest.fail("ran incomplete tree"))
    code, result = invoke(repo, capsys, "--staged")
    assert code == 3 and "node_modules" in result["tool_error"]


def test_dependency_copy_preserves_internal_link_and_executable(repo, packages, tmp_path):
    (packages / "a.js").chmod(0o755)
    (packages / "alias").symlink_to("a.js")
    tree = tmp_path / "snapshot"
    tree.mkdir()
    engine._prepare_staged_dependencies(str(repo), str(tree), {"js"})
    alias = tree / "node_modules/alias"
    assert alias.is_symlink() and alias.resolve() == tree / "node_modules/a.js"
    assert alias.read_bytes() == b"a" * 512 and os.access(alias, os.X_OK)


@pytest.mark.parametrize("problem", ["oversize", "link", "unreadable"])
def test_base_input_errors_stop_both_suites(repo, monkeypatch, capsys, problem):
    (repo / "tracked.py").write_text("value = 2\n")
    if problem == "oversize":
        (repo / "uv.lock").write_bytes(b"x" * 100)
        monkeypatch.setattr(engine, "_INPUT_BYTES", 64)
    elif problem == "link":
        (repo / "uv.lock").symlink_to("tracked.py")
    else:
        original = os.scandir
        directory = repo / "hidden"
        directory.mkdir()

        def denied(path):
            if not isinstance(path, int) and Path(path) == directory:
                raise PermissionError("unreadable directory")
            return original(path)

        monkeypatch.setattr(os, "scandir", denied)
    code, result = invoke(repo, capsys, "--measure-base-coverage")
    assert code == 3 and not result["tests"]["ran"] and "dependency" in result["tool_error"]


def test_package_link_that_only_works_in_source_is_rejected(repo, packages, capsys):
    (packages / "bad").symlink_to(f"../../{repo.name}/node_modules/a.js")
    code, result = invoke(repo, capsys, "--staged")
    assert code == 3 and "node_modules" in result["tool_error"]


def test_package_growth_after_scan_cannot_bypass_limit(repo, packages, capsys, monkeypatch):
    original = engine.regular_chunks

    def changed(path):
        path.write_bytes(b"x" * 4096)
        yield from original(path)

    monkeypatch.setattr(engine, "regular_chunks", changed)
    monkeypatch.setattr(engine, "_DEPENDENCY_BYTES", 2048)
    code, result = invoke(repo, capsys, "--staged")
    assert code == 3 and "node_modules" in result["tool_error"]


@pytest.mark.parametrize("failure", ["missing", "directory", "special"])
def test_untracked_path_lost_after_listing(repo, capsys, monkeypatch, failure):
    path = repo / "new.py"
    path.write_text("value = 1\n")
    original = gitdiff._git

    def listed(root, *args):
        result = original(root, *args)
        if "--others" in args:
            path.unlink()
            if failure == "directory":
                path.mkdir()
            elif failure == "special":
                special_file(path)
        return result

    monkeypatch.setattr(gitdiff, "_git", listed)
    code, result = invoke(repo, capsys, "--include-untracked")
    assert code == 3 and "new.py" in result["tool_error"] and "retry" in result["tool_error"]


def test_real_million_line_input_rejected_before_parsing(repo, capsys):
    (repo / "repeated.txt").write_bytes(b"x\n" * 2_000_000)
    code, result = invoke(repo, capsys, "--include-untracked")
    assert code == 3 and "lines" in result["tool_error"]


def test_python_snapshot_setup_io_error(repo, monkeypatch, capsys):
    (repo / "tracked.py").write_text("value = 2\n")
    git(repo, "add", "-A")

    def full(*args):
        raise OSError("no space left")

    monkeypatch.setattr(engine, "_staged_python_env", full)
    code, result = invoke(repo, capsys, "--staged")
    assert code == 3 and "no space left" in result["tool_error"]


def test_copy_destination_also_charged_to_collection(repo, capsys, monkeypatch):
    path = repo / "tracked.py"
    path.write_bytes(b"x = 1\n" * 500)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "source")
    (repo / "copy.py").write_bytes(path.read_bytes())
    git(repo, "add", "copy.py")
    monkeypatch.setattr(gitdiff, "_MAX_BYTES", 3700)
    code, result = invoke(repo, capsys, "--staged")
    assert code == 3 and "bytes" in result["tool_error"]


def test_short_checkout_blocks_even_when_git_succeeded(repo, monkeypatch, capsys):
    original = gitdiff._git

    def short(root, *args):
        output = original(root, *args)
        if args[0] == "checkout-index":
            (Path(args[-1].removeprefix("--prefix=")) / "tracked.py").write_bytes(b"v")
        return output

    monkeypatch.setattr(gitdiff, "_git", short)
    code, result = invoke(repo, capsys, "--staged")
    assert code == 3 and "tracked.py" in result["tool_error"]


def test_repeated_dependency_input_lines_are_bounded(repo, capsys):
    (repo / "tracked.py").write_text("value = 2\n")
    (repo / "uv.lock").write_bytes(b"#\n" * 1_000_001)
    code, result = invoke(repo, capsys, "--measure-base-coverage")
    assert code == 3 and "lines" in result["tool_error"]


@pytest.mark.parametrize("staged", [True, False])
def test_snapshot_skips_unpopulated_submodule(repo, staged):
    # A gitlink's commit normally isn't in the superproject's object database.
    oid = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * len(oid)},vendor")
    git(repo, "commit", "-qm", "submodule")
    with engine._snapshot(str(repo), "HEAD", set(), staged=staged) as (snapshot, _):
        vendor = Path(snapshot) / "vendor"
        assert vendor.is_dir() and not list(vendor.iterdir())
        assert (Path(snapshot) / "tracked.py").is_file()


@pytest.mark.parametrize("target", ["missing", ".."])
@pytest.mark.parametrize("staged", [True, False])
def test_snapshot_preserves_internal_fixture_links(repo, target, staged):
    git(repo, "config", "core.symlinks", "true")
    (repo / "pkg").mkdir()
    (repo / "pkg/link").symlink_to(target, target_is_directory=True)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "fixture link")
    with engine._snapshot(str(repo), "HEAD", set(), staged=staged) as (snapshot, _):
        snapshot = Path(snapshot).resolve()  # Windows may name the temporary directory with a short path
        link = snapshot / "pkg/link"
        assert link.is_symlink()
        assert link.resolve() == (snapshot if target == ".." else link.parent / target)


@pytest.mark.parametrize("staged", [True, False])
def test_snapshot_accepts_shorter_encoded_checkout(repo, staged):
    (repo / ".gitattributes").write_bytes(b"sample.txt working-tree-encoding=ISO-8859-1\n")
    (repo / "sample.txt").write_bytes(b"caf\xe9")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "encoded")
    assert git(repo, "cat-file", "-s", "HEAD:sample.txt").strip() == "5"
    with engine._snapshot(str(repo), "HEAD", set(), staged=staged) as (snapshot, _):
        assert (Path(snapshot) / "sample.txt").read_bytes() == b"caf\xe9"


def test_staged_snapshot_from_nested_root(repo):
    project = repo / "project"
    project.mkdir()
    (project / "module.py").write_bytes(b"answer = 42\n")
    git(project, "add", "module.py")
    (project / "module.py").write_bytes(b"unstaged")
    with engine._snapshot(str(project), "HEAD", set(), staged=True) as (snapshot, _):
        # Tests run in the checked directory, with the rest of the repository around it.
        assert (Path(snapshot) / "module.py").read_text() == "answer = 42\n"
        assert (Path(snapshot).parent / "tracked.py").read_text() == "value = 1\n"


@pytest.mark.parametrize("external", [True, False])
def test_git_access_warning_only_ignores_external_path(repo, monkeypatch, external):
    path = repo.parent / ".config/git/attributes" if external else repo / ".gitattributes"
    original = gitdiff._run_git

    def warn(argv, **kwargs):
        result = original(argv, **kwargs)
        result.stderr += f"warning: unable to access '{path}': Permission denied\n".encode()
        return result

    monkeypatch.setattr(gitdiff, "_run_git", warn)
    (repo / "tracked.py").write_bytes(b"value = 2\n")
    if external:
        change, = gitdiff.collect_diff(str(repo)).files
        assert change.added == ["value = 2"]
    else:
        with pytest.raises(gitdiff.GitError, match="Permission denied"):
            gitdiff.collect_diff(str(repo))


@pytest.mark.parametrize("staged", [True, False])
def test_snapshot_with_git_230_plumbing(repo, monkeypatch, staged):
    original = gitdiff._run_git

    def older_git(argv, **kwargs):
        if ("ls-files" in argv or "ls-tree" in argv) and any(a.startswith("--format") for a in argv):
            return subprocess.CompletedProcess(argv, 129, b"", b"unknown option: format")
        return original(argv, **kwargs)

    monkeypatch.setattr(gitdiff, "_run_git", older_git)
    with engine._snapshot(str(repo), "HEAD", set(), staged=staged) as (snapshot, _):
        assert (Path(snapshot) / "tracked.py").read_text() == "value = 1\n"


@pytest.mark.parametrize("workspace", [True, False])
def test_staged_package_directory_links(repo, packages, workspace):
    package = repo / "packages/lib" if workspace else packages / ".pnpm/lib/node_modules/lib"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"name":"lib"}')
    (packages / "lib").symlink_to(os.path.relpath(package, packages), target_is_directory=True)
    git(repo, "add", "-A")
    with engine._snapshot(str(repo), "HEAD", {"js"}, staged=True) as (snapshot, _):
        snapshot = Path(snapshot).resolve()
        link = snapshot / "node_modules/lib"
        assert link.is_symlink() and link.resolve() == snapshot / package.relative_to(repo)
        assert (link / "package.json").read_text() == '{"name":"lib"}'


def test_staged_shrinking_filter(repo):
    git(repo, "config", "filter.fixture.clean", "sed 's/^/prefix:/'")
    git(repo, "config", "filter.fixture.smudge", "sed 's/^prefix://'")
    git(repo, "config", "filter.fixture.required", "true")
    (repo / ".gitattributes").write_bytes(b"fixture.txt filter=fixture\n")
    (repo / "fixture.txt").write_bytes(b"content\n")
    git(repo, "add", "-A")
    assert git(repo, "show", ":fixture.txt").startswith("prefix:")
    with engine._snapshot(str(repo), "HEAD", set(), staged=True) as (snapshot, _):
        assert (Path(snapshot) / "fixture.txt").read_text() == "content\n"


@pytest.mark.parametrize("staged", [True, False])
def test_incomplete_batch_sizes_block_before_checkout(repo, monkeypatch, staged):
    original = gitdiff._run_git

    def truncate(argv, **kwargs):
        assert "worktree" not in argv
        result = original(argv, **kwargs)
        if "ls-tree" in argv:
            result.stdout = result.stdout[:-1]
        return result

    monkeypatch.setattr(gitdiff, "_run_git", truncate)
    with (
        pytest.raises(engine._DependencyUnavailable, match="incomplete Git snapshot listing"),
        engine._snapshot(str(repo), "HEAD", set(), staged=staged),
    ):
        pytest.fail("ran without all object sizes")


def test_dangling_link_cannot_escape_via_installed_workspace(repo, packages):
    git(repo, "config", "core.symlinks", "true")
    (repo / "lib").mkdir()
    (repo / "lib/package.json").write_text('{"name":"@scope/lib"}')
    (packages / "@scope").mkdir()
    (packages / "@scope/lib").symlink_to(Path("../../lib"), target_is_directory=True)
    (repo / "link").symlink_to("node_modules/@scope/lib/../../outside")
    git(repo, "add", "-A")
    if os.name == "nt":
        # Windows drops "lib/.." by name without following the link, so the target stays inside.
        with engine._snapshot(str(repo), "HEAD", {"js"}, staged=True) as (snapshot, _):
            snapshot = Path(snapshot).resolve()
            assert (snapshot / "link").resolve().is_relative_to(snapshot)
        return
    with (
        pytest.raises(engine._DependencyUnavailable, match="link escapes snapshot"),
        engine._snapshot(str(repo), "HEAD", {"js"}, staged=True),
    ):
        pytest.fail("ran with a link outside the snapshot")
