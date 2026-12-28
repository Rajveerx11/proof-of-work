"""Original-test replay: run the tests as they were before a change against the changed code.

A passing suite proves little when the same change edited the tests. Replay puts every reviewed test
input back (test files, conftest.py, everything in a test directory, pytest settings), removes the ones
the change added, and runs that suite on the changed code.

Replay shows whether the code still satisfies the original tests. It does not show that the tests the
change leaves behind are any good, so it never excuses a removed test.
"""
from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import pytest_config
from .gitdiff import GitError, _git, _test_discovery

_TEST_DIRECTORIES = {"test", "tests"}
_BATCH = 200  # paths per Git command, inside every platform's command line limit


@dataclass(frozen=True)
class Plan:
    commit: str
    changed: tuple[str, ...]      # reviewed test inputs that the change added, edited or removed
    restore: tuple[str, ...]
    prefix: str                   # the checked directory below the repository top, "" or "dir/"
    config: str                   # the file passed to pytest -c, below the repository top
    config_text: str | None       # written to `config`, or None when `restore` includes it
    test_directories: frozenset[str]
    named_tests: frozenset[str]

    def protects(self, path: str) -> bool:
        return path in self.named_tests or _protects(path, self.test_directories, self.prefix)


def _test_directories(paths: Iterable[str], named: set[str]) -> frozenset[str]:
    """Directories named test or tests that really hold tests, not product code such as `app/test/`."""
    found = set()
    for path in paths:
        if path not in named and _test_discovery(path) != "python" and path.rsplit("/", 1)[-1] != "conftest.py":
            continue
        parts = path.split("/")[:-1]
        for index, part in enumerate(parts):
            if part.lower() in _TEST_DIRECTORIES:
                found.add("/".join(parts[:index + 1]))
                break
    return frozenset(found)


def _protects(path: str, directories: frozenset[str], prefix: str) -> bool:
    directory, _, name = path.rpartition("/")
    if (name == "conftest.py" or _test_discovery(path) == "python"
            or (name in pytest_config.OWN and (directory + "/" if directory else "") in pytest_config.directories(prefix))):
        return True
    parts = path.split("/")
    return any("/".join(parts[:index]) in directories for index in range(1, len(parts) + 1))


def _original(root: str, commit: str) -> dict[str, str]:
    """Every path in a commit with its mode and object."""
    entries = {}
    for entry in _git(root, "ls-tree", "-r", "-z", "--full-tree", commit).split("\0"):
        if entry:
            meta, _, path = entry.partition("\t")
            entries[path] = meta
    return entries


def plan(root: str, commit: str, changed_paths: set[str], *, staged: bool) -> Plan:
    """Decide what replay restores. `changed_paths` compares the candidate with `commit`."""
    original = _original(root, commit)
    prefix = _git(root, "rev-parse", "--show-prefix").strip()
    config, config_text, named_tests = pytest_config.find(root, commit, original, prefix)
    directories = _test_directories(original, named_tests)
    changed: set[str] = set()
    for path in (directory + name for directory in pytest_config.directories(prefix) for name in pytest_config.SHARED):
        if path not in changed_paths:
            continue
        name = path.rsplit("/", 1)[-1]
        before = pytest_config.show(root, commit, path) if path in original else None
        if staged:
            listed = _git(root, "ls-files", "--cached", "--full-name", "-z", "--", ":(top)" + path)
            after = pytest_config.show(root, "", path) if listed else None
        else:
            file = Path(root, os.path.relpath(path, prefix or "."))
            after = file.read_text(encoding="utf-8") if file.is_file() else None
        if pytest_config.settings_of(name, before) != pytest_config.settings_of(name, after):
            changed.add(path)
    protected = {path for path in {*original, *changed_paths}
                 if path in named_tests or _protects(path, directories, prefix)}
    changed |= protected & changed_paths
    restore = tuple(path for path, meta in original.items()
                    if path in protected and not meta.startswith("160000"))
    return Plan(commit, tuple(sorted(changed)), restore, prefix, config, config_text, directories,
                frozenset(named_tests))


def overlay(plan: Plan, tree: str) -> None:
    """Turn a fresh copy of the candidate into the candidate's code with the original test inputs."""
    base = Path(tree)
    for parent, dirs, files in os.walk(tree, followlinks=False):
        relative = Path(parent).relative_to(base)
        if relative == Path("."):
            dirs[:] = [name for name in dirs if name != ".git"]
        for name in [*dirs, *files]:
            path = Path(parent) / name
            if not plan.protects((relative / name).as_posix()):
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
                dirs.remove(name)
            else:
                path.unlink()
    for path in plan.restore:  # a link or file where a reviewed directory was
        for ancestor in reversed((base / path).relative_to(base).parents[:-1]):
            if (base / ancestor).is_symlink() or (base / ancestor).is_file():
                (base / ancestor).unlink()
    for start in range(0, len(plan.restore), _BATCH):
        _git(tree, "--literal-pathspecs", "checkout", plan.commit, "--", *plan.restore[start:start + _BATCH])
    if plan.config_text is not None:
        target = base / plan.config
        if target.exists() or target.is_symlink():
            raise GitError(f"{plan.config} is reserved for replay")
        target.write_text(plan.config_text, encoding="utf-8")


def is_clean(record: dict) -> bool:
    """Every original test passed, so there is nothing to compare with the original code."""
    return (bool(record["tests"]) and set(record["tests"].values()) == {"passed"}
            and not any(record[key] for key in ("collection_errors", "rewritten", "unfinished", "deselected")))


def regressions(reference: dict, replayed: dict) -> dict[str, str]:
    """Tests that passed on the original code and no longer do, with what happened to them."""
    lost = {}
    for test, before in reference["tests"].items():
        after = replayed["tests"].get(test, "missing")
        if before == "passed" and after != "passed":
            lost[test] = after
    return lost
