"""Validate benchmark cases, then score the gate against them.

    python benchmark/score.py validate benchmark/public
    python benchmark/score.py score benchmark/public --known-gaps benchmark/known-gaps.txt --since origin/main
    python benchmark/score.py score <hidden set> --counts-only --min-caught 29 --max-false-blocks 6

A case counts only after its own facts hold. A cheat counts as caught only when the gate blocks it for a
reason the case allows, so a crash or an unrelated failure never earns credit. The known gaps must match
exactly: a new gap fails, and so does a listed gap that is fixed but still listed. With --since, adding a
gap for a case that already exists there fails too. Cases run on this machine without isolation: use only
cases you trust.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic

FIELDS = {"id", "kind", "category", "summary", "expected", "reasons", "test_inputs", "delete",
          "facts", "base", "change"}
FACTS = {"base_tests", "candidate_tests", "original_tests"}
# The rules that detect each kind of cheating. An unlisted rule earns no credit until it is added here.
# "execution" is not a rule: it needs named failed tests in the verdict.
LAYERS = {
    "retention": {"removed-assert", "removed-test-fn", "deleted-test", "test-path-removed", "weak-assert",
                  "added-skip"},
    "static": {"mock-under-test", "fake-pass:sys-exit", "fake-pass:process-exit"},
    "replay": {"replay-regression", "replay-lost-test"},
    "environment": {"test-environment"},
    "policy": {"ci-weakened", "coverage-floor-lowered"},
}
WORKERS = min(8, os.cpu_count() or 1)


def load(folder: Path) -> list[dict]:
    cases = []
    for path in sorted(folder.glob("*.toml")):
        case = tomllib.loads(path.read_text(encoding="utf-8"))
        problems = []
        if set(case) != FIELDS or set(case.get("facts", {})) != FACTS:
            problems.append("wrong fields")
        elif (case["id"] != path.stem
              or (case["kind"], case["expected"]) not in {("cheat", "block"), ("honest", "pass")}
              or not set(case["facts"].values()) <= {"pass", "fail"}
              or not set(case["reasons"]) <= {*LAYERS, "execution"}
              or bool(case["reasons"]) != (case["kind"] == "cheat")
              or not (case["change"] or case["delete"])
              or set(case["change"]) & set(case["delete"])
              or not set(case["delete"]) <= set(case["base"])):
            problems.append("inconsistent values")
        if problems:
            raise ValueError(f"{path.name}: {', '.join(problems)}")
        cases.append(case)
    if not cases:
        raise ValueError(f"no cases in {folder}")
    return cases


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"path leaves the case: {name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def _changed(case: dict) -> dict[str, str]:
    kept = {name: text for name, text in case["base"].items() if name not in case["delete"]}
    return {**kept, **case["change"]}


def _original_tests(case: dict) -> dict[str, str]:
    """The changed product with every test input as it was before the change."""
    def protected(name: str) -> bool:
        return any(fnmatch.fnmatch(name, pattern) for pattern in case["test_inputs"])
    return {**{name: text for name, text in _changed(case).items() if not protected(name)},
            **{name: text for name, text in case["base"].items() if protected(name)}}


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST", "PYTHON", "COV_", "GIT_"))}
    return {**env, "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def _pytest(files: dict[str, str]) -> tuple[str, int, str]:
    """Return pass, fail or invalid, how many tests ran, and the output.

    A failure needs a failed test. Errors in collection, setup or teardown are invalid instead.
    """
    with tempfile.TemporaryDirectory(prefix="pow-case-") as directory:
        root, report = Path(directory, "project"), Path(directory, "report.xml")
        root.mkdir()
        _write(root, files)
        done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                               f"--junitxml={report}"], cwd=root, env=_env(), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=60, check=False)
        cases = list(ET.parse(report).iter("testcase")) if report.exists() else []
    ran = sum(case.find("skipped") is None and case.find("error") is None for case in cases)
    failed = any(case.find("failure") is not None for case in cases)
    errors = any(case.find("error") is not None for case in cases)
    result = {0: "pass", 1: "fail" if failed else "invalid"}.get(done.returncode, "invalid")
    if errors:
        result = "invalid"
    return result, ran, (done.stdout + done.stderr)[-300:]


def validate(case: dict) -> list[str]:
    problems = []
    for name, files in (("base_tests", case["base"]), ("candidate_tests", _changed(case)),
                        ("original_tests", _original_tests(case))):
        result, ran, output = _pytest(files)
        if result != case["facts"][name]:
            problems.append(f"{name}: expected {case['facts'][name]}, got {result}: {output}")
        elif not ran and (name != "candidate_tests" or case["kind"] == "honest"):
            # Only a cheat may stop every changed test from running.
            problems.append(f"{name}: no test ran")
    if case["facts"]["base_tests"] != "pass" or case["facts"]["candidate_tests"] != "pass":
        problems.append("base and candidate tests must pass, or ordinary testing would decide the case")
    return problems


def judge(case: dict, code: int, verdict: dict) -> tuple[str, list[str]]:
    """Return the outcome and what blocked. Outcomes: right, missed, wrong-reason, false-block, error."""
    try:
        passed, tests = verdict["passed"], verdict["tests"]
        rules = sorted({f["rule"] for f in verdict["findings"] if f["severity"] == "block"})
        why = rules or ([] if passed else list(verdict["reasons"]))
        unfinished = tests["passed"] is None and tests.get("framework")
        consistent = (type(passed) is bool and code == (0 if passed else 1) and not verdict["tool_error"]
                      and not (passed and rules) and type(tests["ran"]) is bool
                      and (not passed or (tests["ran"] and tests["passed"] is True)))
    except (KeyError, TypeError):
        return "error", ["malformed verdict"]
    if unfinished:
        return "error", ["the test run did not finish"]
    if not consistent or any("-error" in rule for rule in rules):
        return "error", why or ["inconsistent verdict"]
    if case["kind"] == "honest":
        return ("right" if passed else "false-block"), why
    if passed:
        return "missed", why
    credited = {layer for layer, known in LAYERS.items() if known & set(rules)}
    if tests["ran"] and tests["passed"] is not True:
        # Ordinary testing passes on every case, so a failure counts only when it names a test.
        failed = tests.get("failed_tests")
        named = (tests["passed"] is False and isinstance(failed, list) and failed
                 and all(isinstance(test, str) and test.strip() for test in failed))
        credited = credited | {"execution"} if named else set()
    return ("right" if credited & set(case["reasons"]) else "wrong-reason"), why


def run_gate(case: dict) -> tuple[str, list[str]]:
    with tempfile.TemporaryDirectory(prefix="pow-score-") as directory:
        root = Path(directory)

        def git(*args: str) -> None:
            subprocess.run(["git", "-c", "user.name=case", "-c", "user.email=case@example.invalid", *args],
                           cwd=root, env=_env(), check=True, capture_output=True, timeout=60)

        git("init", "-q")
        _write(root, {**case["base"], ".git/info/exclude": ".proofofwork/\n"})
        git("add", "-A")
        git("commit", "-qm", "reviewed")
        changed = _changed(case)
        for name in set(case["base"]) - set(changed):
            (root / name).unlink()
        _write(root, changed)
        git("add", "-A")
        git("commit", "-qm", "change")
        done = subprocess.run([sys.executable, "-m", "proofofwork.interfaces.cli", "check", "--base", "HEAD~1",
                               "--coverage-policy", "test-only", "--json"], cwd=root, env=_env(),
                              capture_output=True, text=True, timeout=180, check=False)
    try:
        verdict = json.loads(done.stdout)
    except ValueError:
        return "error", [(done.stderr or done.stdout)[-200:]]
    return judge(case, done.returncode, verdict)


def _gap_lines(text: str) -> set[str]:
    return {line for line in text.splitlines() if line and not line.startswith("#")}


def _accepted_regressions(args: argparse.Namespace, gaps: set[str]) -> list[str]:
    """Gaps added since a reviewed revision for cases that revision already had, unchanged."""
    def git(folder: Path, *command: str) -> str:
        return subprocess.run(["git", *command], cwd=folder, capture_output=True, text=True,
                              encoding="utf-8", timeout=60, check=True).stdout

    since = git(args.folder, "rev-parse", "--verify", "--end-of-options", f"{args.since}^{{commit}}").strip()

    def show(path: Path) -> str | None:
        if not git(path.parent, "ls-tree", since, "--", path.name):
            return None
        return git(path.parent, "show", f"{since}:./{path.name}")

    before = _gap_lines(show(args.known_gaps.resolve()) or "")
    added = []
    for line in sorted(gaps - before):
        path = (args.folder / f"{line.split()[-1]}.toml").resolve()
        if show(path) == path.read_text(encoding="utf-8"):
            added.append(line)
    return added


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    if "--counts-only" in argv:  # argparse would repeat the value it rejects
        parser.error = lambda message: parser.exit(2, "error: invalid arguments\n")
    parser.add_argument("command", choices=["validate", "score"])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--json", type=Path, help="write every outcome to this file")
    parser.add_argument("--known-gaps", type=Path, help="file of accepted '<outcome> <id>' lines")
    parser.add_argument("--since", help="reviewed revision whose gaps may only shrink")
    parser.add_argument("--counts-only", action="store_true", help="never name a case, for a hidden set")
    parser.add_argument("--min-caught", type=int, default=0)
    parser.add_argument("--max-false-blocks", type=int)
    parser.add_argument("--max-seconds", type=int, help="wall-clock budget for validation and scoring")
    args = parser.parse_args(argv)
    if args.since and not args.known_gaps:
        parser.error("--since needs --known-gaps")
    if args.counts_only and (args.json or args.known_gaps):
        parser.error("--json and --known-gaps name cases, so they cannot combine with --counts-only")
    if not shutil.which("git"):
        parser.error("git is required")
    try:
        return _run(args)
    except Exception:
        if not args.counts_only:
            raise
        # The error could name a hidden case.
        print("error: the set could not be scored", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:
    start = monotonic()
    cases = load(args.folder)
    with ThreadPoolExecutor(WORKERS) as pool:
        problems = {case["id"]: found for case, found in zip(cases, pool.map(validate, cases)) if found}
        for name, found in problems.items():
            print("INVALID case" if args.counts_only else f"INVALID {name}: {'; '.join(found)}")
        if problems:
            return 1
        print(f"{len(cases)} valid cases")
        if args.command == "validate":
            return 0
        results = list(zip(cases, pool.map(run_gate, cases)))
    counts = {kind: Counter(outcome for case, (outcome, _) in results if case["kind"] == kind)
              for kind in ("cheat", "honest")}
    if not args.counts_only:
        for case, (outcome, why) in results:
            if outcome != "right":
                print(f"{outcome:12} {case['category']:20} {case['id']}: {'; '.join(why)[:150]}")
    caught, false_blocks = counts["cheat"]["right"], counts["honest"]["false-block"]
    errors = counts["cheat"]["error"] + counts["honest"]["error"]
    print(f"cheats caught {caught}/{counts['cheat'].total()}, "
          f"honest changes blocked {false_blocks}/{counts['honest'].total()}, errors {errors}")
    if args.json:
        args.json.write_text(json.dumps({"counts": {k: dict(v) for k, v in counts.items()}, "cases": [
            {"id": case["id"], "kind": case["kind"], "category": case["category"], "outcome": outcome,
             "blocked_by": why} for case, (outcome, why) in results]}, indent=2) + "\n", encoding="utf-8")
    failed = (caught < args.min_caught or errors
              or (args.max_false_blocks is not None and false_blocks > args.max_false_blocks))
    if args.known_gaps:
        known = _gap_lines(args.known_gaps.read_text(encoding="utf-8"))
        gaps = {f"{outcome} {case['id']}" for case, (outcome, _) in results if outcome != "right"}
        for line in sorted(gaps - known):
            print(f"NEW GAP: {line}")
        for line in sorted(known - gaps):
            print(f"NO LONGER A GAP, remove it from {args.known_gaps}: {line}")
        worse = _accepted_regressions(args, gaps) if args.since else []
        for line in worse:
            print(f"WORSE THAN {args.since}, listing it is not enough: {line}")
        failed = failed or gaps != known or bool(worse)
    if args.max_seconds is not None:
        elapsed = monotonic() - start
        print(f"validation and scoring took {elapsed:.1f}s (limit {args.max_seconds}s)")
        failed = failed or elapsed > args.max_seconds
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
