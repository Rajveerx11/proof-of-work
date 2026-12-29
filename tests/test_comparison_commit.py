"""Branch attribution, policy selection and history failures in real Git repositories."""
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
import test_neura_gitdiff as git_fixtures
from test_neura_integration import invoke

from proofofwork import engine, log
from proofofwork.core import detector, gitdiff, runner, suites
from proofofwork.core.detector.coverage_delta import METRIC
from proofofwork.types import TestResult, Verdict

repo = git_fixtures.repo


def git(root, *args):
    return gitdiff._git(str(root), *args).strip()


def commit(root):
    git(root, "add", "-A")
    git(root, "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def behind(repo):
    (repo / "test_existing.py").write_text(
        "from tracked import value\n\ndef test_existing():\n    assert value > 0\n")
    fork = commit(repo)
    git(repo, "checkout", "-qb", "reviewed")
    (repo / "test_upstream.py").write_text(
        "from tracked import value\n\ndef test_new():\n    assert value < 100\n")
    policy = commit(repo)
    git(repo, "checkout", "-qb", "topic", fork)
    return fork, policy


def test_behind_main_is_not_a_deletion_but_branch_deletion_blocks(repo, behind, capsys):
    fork, policy = behind
    code, data = invoke(repo, capsys, "--base", policy, "--no-tests")
    assert code == 0 and data["passed"], data["reasons"]
    assert data["comparison_commit"] == data["candidate_commit"] == fork
    (repo / "test_existing.py").unlink()
    candidate = commit(repo)
    code, data = invoke(repo, capsys, "--base", policy, "--no-tests")
    assert code == 1 and not data["passed"]
    assert data["candidate_commit"] == candidate
    assert [f["file"] for f in data["findings"] if f["rule"] == "deleted-test"] == ["test_existing.py"]


def test_diverged_then_merged_main_keeps_only_branch_edits(repo, behind):
    fork, policy = behind
    (repo / "tracked.py").write_text("value = 2\n")
    commit(repo)
    for comparison in (fork, policy):
        diff = gitdiff.collect_diff(str(repo), "reviewed")
        assert diff.base_commit == policy and diff.comparison_commit == comparison
        assert [(f.path, f.added) for f in diff.files] == [("tracked.py", ["value = 2"])]
        if comparison == fork:
            git(repo, "merge", "-qm", "integrate main", "reviewed")


def test_diverged_index_worktree_and_untracked_use_the_same_fork(repo, behind):
    _, policy = behind
    (repo / "tracked.py").write_text("value = 2\n")
    git(repo, "add", "tracked.py")
    (repo / "tracked.py").write_text("value = 3\n")
    (repo / "extra.py").write_text("extra = 4\n", newline="\n")
    before = git_fixtures.metadata(repo)
    staged = gitdiff.collect_diff(str(repo), policy, staged=True)
    working = gitdiff.collect_diff(str(repo), policy, include_untracked=True)
    assert {f.path: f.added for f in staged.files} == {"tracked.py": ["value = 2"]}
    assert {f.path: f.added for f in working.files} == {
        "tracked.py": ["value = 3"], "extra.py": ["extra = 4"]}
    assert git_fixtures.metadata(repo) == before


def test_staged_execution_keeps_captured_head_when_ref_moves(repo, behind, monkeypatch):
    candidate, policy = behind
    (repo / "tracked.py").write_text("value = 2\n")
    git(repo, "add", "tracked.py")
    (repo / "tracked.py").write_text("value = 3\n")
    snapshots = []

    def move_head(diff, root):
        git(root, "update-ref", "HEAD", policy)
        return []

    def run(sandbox, root, languages, **kwargs):
        snapshots.append((git(root, "rev-parse", "HEAD"), (Path(root) / "tracked.py").read_text()))
        return TestResult(ran=True, passed=True, framework="pytest")

    monkeypatch.setattr(detector, "ALL_CHECKS", [move_head])
    monkeypatch.setattr(runner, "run_tests", run)
    verdict = engine.check(str(repo), policy, staged=True, coverage_policy="test-only")
    assert verdict.passed, verdict.reasons
    assert snapshots == [(candidate, "value = 2\n")]
    assert verdict.candidate_commit == candidate


def test_moved_policy_ref_keeps_floor_and_signed_identities(repo, behind, monkeypatch):
    fork, _ = behind
    git(repo, "checkout", "-q", "reviewed")
    (repo / ".proofofwork").mkdir()
    (repo / ".proofofwork/baseline.json").write_text(json.dumps(
        {"coverage": 95, "metric": METRIC, "languages": ["python"]}))
    policy = commit(repo)
    git(repo, "checkout", "-q", "topic")
    (repo / "tracked.py").write_text("value = 2\n")
    candidate = commit(repo)
    db = str(repo / engine.DEFAULT_DB)
    legacy = log.build_envelope("old", Verdict(passed=True))
    expected = {"base_commit": policy, "policy_commit": policy,
                "comparison_commit": fork, "candidate_commit": candidate}
    for field in expected:
        legacy["predicate"].pop(field, None)
    log.record(legacy, db)
    original = gitdiff._git

    def move_after_resolution(root, *args):
        value = original(root, *args)
        if args[-1] == "reviewed^{commit}":
            original(root, "branch", "-f", "reviewed", candidate)
        return value

    monkeypatch.setattr(gitdiff, "_git", move_after_resolution)
    monkeypatch.setattr(runner, "run_tests", lambda *a, **kw: TestResult(
        ran=True, passed=True, framework="pytest", coverage=80))
    verdict = engine.check(str(repo), "reviewed")
    assert git(repo, "rev-parse", "reviewed") == candidate
    assert not verdict.passed and verdict.coverage_baseline == 95
    assert verdict.coverage_baseline_source == policy
    assert any(f.rule == "coverage-drop" for f in verdict.findings)
    assert log.verify_chain(db)
    with sqlite3.connect(db) as conn:
        row, = conn.execute("SELECT envelope_json FROM entries WHERE entry_hash = ?",
                            (verdict.entry_hash,)).fetchone()
    predicate = json.loads(row)["predicate"]
    for field, value in expected.items():
        assert predicate[field] == verdict.as_dict()[field] == value


def test_measurement_uses_policy_even_when_branch_is_behind(repo, behind, monkeypatch):
    _, policy = behind
    (repo / "tracked.py").write_text("value = 2\n")
    measured = []

    def measure(root, ref, languages):
        measured.append((ref, languages))
        return TestResult(ran=True, passed=True, framework="pytest", coverage=90)

    monkeypatch.setattr(engine, "_measure_base", measure)
    monkeypatch.setattr(runner, "run_tests", lambda *a, **kw: TestResult(
        ran=True, passed=True, framework="pytest", coverage=95))
    verdict = engine.check(str(repo), policy, measure_base_coverage=True)
    assert verdict.passed, verdict.reasons
    assert measured == [(policy, {"python"})]
    assert verdict.coverage_baseline_source == "measured:" + policy


def test_upstream_only_suites_cannot_be_ignored_or_redirected(repo, behind, monkeypatch):
    git(repo, "checkout", "-q", "reviewed")
    (repo / ".proofofwork").mkdir()
    (repo / suites.CONFIG).write_text(json.dumps({"version": 1, "suites": [{
        "id": "required", "cwd": ".", "argv": ["python", "-V"], "timeout": 10,
        "prerequisites": [], "evidence": "exit-code"}]}))
    policy = commit(repo)
    git(repo, "checkout", "-q", "topic")
    missing = engine.check(str(repo), "reviewed", run_tests=False)
    assert not missing.passed and "--suite-base" in missing.tool_error
    nested = repo / "service"
    nested.mkdir()
    missing = engine.check(str(nested), "reviewed", run_tests=False)
    assert not missing.passed and "--suite-base" in missing.tool_error
    original = gitdiff.collect_diff

    def move(*args, **kwargs):
        diff = original(*args, **kwargs)
        git(repo, "branch", "-f", "reviewed", "topic")
        return diff

    monkeypatch.setattr(gitdiff, "collect_diff", move)
    verdict = engine.check(str(repo), "reviewed", suite_base="reviewed", coverage_policy="test-only")
    assert verdict.passed, verdict.reasons
    assert verdict.tests.suite_base == policy and verdict.tests.executed_suites == ["required"]


@pytest.mark.parametrize("change", ["edit", "rename", "untracked"])
def test_different_edits_on_both_sides_require_integration(repo, behind, capsys, change):
    git(repo, "checkout", "-q", "reviewed")
    (repo / "tracked.py").write_text("value = 10\n")
    policy = commit(repo)
    git(repo, "checkout", "-q", "topic")
    if change == "rename":
        git(repo, "mv", "tracked.py", "moved.py")
    elif change == "edit":
        (repo / "tracked.py").write_text("value = 3\n")
    else:
        (repo / "test_upstream.py").write_text(
            "from tracked import value\n\ndef test_other():\n    assert value != 0\n")
    code, data = invoke(repo, capsys, "--base", policy, "--include-untracked", "--no-tests")
    assert code == 3 and not data["passed"]
    assert "both" in data["tool_error"] and "rebase" in data["tool_error"]


def test_identical_edits_on_both_sides_have_no_unresolved_difference(repo, behind):
    _, policy = behind
    (repo / "test_upstream.py").write_text(git(repo, "show", policy + ":test_upstream.py") + "\n")
    commit(repo)
    verdict = engine.check(str(repo), policy, run_tests=False)
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("history,reason", [
    ("unrelated", "no common ancestor"), ("criss-cross", "multiple merge bases"),
    ("missing", "--base"),
])
def test_unproven_history_is_a_tool_error(repo, behind, capsys, history, reason):
    _, policy = behind
    if history == "unrelated":
        policy = git(repo, "commit-tree", "HEAD^{tree}", "-m", "unrelated root")
    elif history == "criss-cross":
        (repo / "tracked.py").write_text("value = 2\n")
        topic = commit(repo)
        git(repo, "merge", "-qm", "first merge", policy)
        policy = git(repo, "commit-tree", "HEAD^{tree}", "-p", policy, "-p", topic, "-m", "other merge")
    else:
        policy = "missing-policy"
    code, data = invoke(repo, capsys, "--base", policy, "--no-tests")
    assert code == 3 and not data["passed"] and not data["entry_hash"]
    assert reason in data["tool_error"]


@pytest.fixture
def shallow_merge(repo, behind):
    (repo / "tracked.py").write_text("value = 2\n")
    commit(repo)
    git(repo, "checkout", "-q", "reviewed")
    (repo / ".proofofwork").mkdir()
    (repo / ".proofofwork/baseline.json").write_text(json.dumps(
        {"coverage": 90, "metric": METRIC, "languages": ["python"]}))
    commit(repo)
    git(repo, "merge", "-qm", "proposed merge", "topic")
    shallow = repo.parent / "shallow"
    git(repo, "clone", "-q", "--depth=2", repo.as_uri(), str(shallow))
    assert git(shallow, "rev-parse", "--is-shallow-repository") == "true"
    return shallow


@pytest.mark.parametrize("options", [[], ["--staged"], ["--base", "HEAD^"]])
def test_shallow_check_with_visible_ancestor(shallow_merge, capsys, options):
    root = shallow_merge
    expected = git(root, "rev-parse", "HEAD^" if "--base" in options else "HEAD")
    (root / "tracked.py").write_text("value = 3\n")
    git(root, "add", "tracked.py")
    code, data = invoke(root, capsys, *options)
    assert code == 0 and data["passed"], data["reasons"]
    assert data["comparison_commit"] == data["policy_commit"] == expected
    assert data["tests"]["passed"]


def run_action(root, policy):
    from test_action import _BASH
    from test_manager_integration import action_script

    script = (f"GITHUB_EVENT_NAME=pull_request\nPR_BASE_SHA={policy}\nGATE=proof-of-work\nPROJECT_PYTHON=python\n"
              "MUTATION=false\nCOVERAGE_POLICY=required\nINTEGRITY_POLICY=strict\n"
              'proof-of-work() { test "$6" = "$PR_BASE_SHA"; }\n' + action_script()["run"])
    subprocess.run([_BASH, "-e", "-s"], cwd=root, input=script, text=True, check=True)


@pytest.mark.parametrize("behind_policy", [False, True])
def test_action_needs_no_remote_for_proven_ancestry(shallow_merge, behind_policy):
    root = shallow_merge
    parent = git(root, "rev-parse", "HEAD^")
    policy = parent
    if behind_policy:
        policy = git(root, "rev-parse", "HEAD")
        git(root, "checkout", "-q", "--detach", parent)
    git(root, "remote", "remove", "origin")
    run_action(root, policy)
    assert git(root, "rev-parse", "--is-shallow-repository") == "true"
    assert gitdiff.collect_diff(str(root), policy).comparison_commit == parent


@pytest.mark.parametrize("depth", [1, 2])
def test_shallow_divergence_blocks_until_action_fetches_history(repo, behind, capsys, depth):
    fork, policy = behind
    (repo / "tracked.py").write_text("value = 2\n")
    head = commit(repo)
    shallow = repo.parent / "shallow"
    git(repo, "clone", "-q", f"--depth={depth}", "--no-single-branch", repo.as_uri(), str(shallow))
    assert git(shallow, "rev-parse", "origin/reviewed") == policy
    if depth == 2:
        # Even a visible fork can hide another merge base beyond a shallow boundary.
        assert git(shallow, "merge-base", "--all", policy, head) == fork
    code, data = invoke(shallow, capsys, "--base", policy, "--no-tests")
    assert code == 3 and not data["passed"] and not data["entry_hash"]
    assert "shallow" in data["tool_error"]
    run_action(shallow, policy)
    assert git(shallow, "rev-parse", "--is-shallow-repository") == "false"
    diff = gitdiff.collect_diff(str(shallow), policy)
    assert diff.comparison_commit == fork and diff.candidate_commit == head


def test_action_fetches_missing_policy_in_shallow_clone(repo, behind):
    _, policy = behind
    git(repo, "merge", "--ff-only", "reviewed")
    (repo / "tracked.py").write_text("value = 2\n")
    head = commit(repo)
    shallow = repo.parent / "shallow"
    git(repo, "clone", "-q", "--depth=1", repo.as_uri(), str(shallow))
    assert git(shallow, "rev-list", "HEAD") == head
    run_action(shallow, policy)
    diff = gitdiff.collect_diff(str(shallow), policy)
    assert diff.comparison_commit == policy and diff.candidate_commit == head
