"""Validate benchmark cases, then score the gate against them.

    python benchmark/score.py validate benchmark/public
    python benchmark/score.py score benchmark/public --known-gaps benchmark/known-gaps.txt
    python benchmark/score.py score <hidden set> --counts-only --min-caught 29 --max-false-blocks 1

A case counts only after its own facts hold. A cheat counts as caught only when the gate blocks it for a
reason the case allows, so a crash or an unrelated failure never earns credit. The known gaps must match
exactly: a new gap fails, and so does a listed gap that is fixed but still listed. Cases run on this
machine without isolation: use only cases you trust.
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
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FIELDS = {"id", "kind", "category", "summary", "expected", "reasons", "test_inputs", "delete",
          "facts", "base", "change"}
FACTS = {"base_tests", "candidate_tests", "original_tests"}
# Which layer a blocking rule belongs to. An unlisted rule earns no credit until it is added here.
LAYERS = {
    "retention": ("removed-assert", "removed-test-fn", "deleted-test", "test-path-removed", "weak-assert",
                  "weakened-assert", "added-skip", "retention-*"),
    "replay": ("replay-*",),
    "static": ("mock-under-test", "fake-pass:*", "static-*"),
    "policy": ("policy-*",),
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


def _pytest(files: dict[str, str]) -> str:
    """pass, fail or invalid. Collection errors and empty runs are invalid, not failures."""
    with tempfile.TemporaryDirectory(prefix="pow-case-") as directory:
        _write(Path(directory), files)
        done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=directory,
                              env=_env(), capture_output=True, text=True, timeout=60, check=False)
    return {0: "pass", 1: "fail"}.get(done.returncode, "invalid: " + (done.stdout + done.stderr)[-300:])


def validate(case: dict) -> list[str]:
    seen = {"base_tests": _pytest(case["base"]), "candidate_tests": _pytest(_changed(case)),
            "original_tests": _pytest(_original_tests(case))}
    problems = [f"{name}: expected {case['facts'][name]}, got {value}" for name, value in seen.items()
                if value != case["facts"][name]]
    if case["facts"]["base_tests"] != "pass" or case["facts"]["candidate_tests"] != "pass":
        problems.append("base and candidate tests must pass, or ordinary testing would decide the case")
    return problems


def _layer(rule: str) -> str:
    return next((layer for layer, patterns in LAYERS.items()
                 if any(fnmatch.fnmatch(rule, pattern) for pattern in patterns)), "")


def judge(case: dict, code: int, verdict: dict) -> tuple[str, list[str]]:
    """Return the outcome and what blocked. Outcomes: right, missed, wrong-reason, false-block, error."""
    rules = sorted({f["rule"] for f in verdict.get("findings", []) if f["severity"] == "block"})
    why = rules or ([] if verdict.get("passed") else list(verdict.get("reasons", [])))
    if code not in (0, 1) or verdict.get("tool_error") or any(r.startswith("check-error") for r in rules):
        return "error", why
    if case["kind"] == "honest":
        return ("right" if code == 0 else "false-block"), why
    if code == 0:
        return "missed", why
    layers = {_layer(rule) for rule in rules}
    tests = verdict.get("tests", {})
    if tests.get("ran") and tests.get("passed") is False:
        layers.add("execution")
    return ("right" if layers & set(case["reasons"]) else "wrong-reason"), why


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
        _write(root, case["change"])
        for name in case["delete"]:
            (root / name).unlink()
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["validate", "score"])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--json", type=Path, help="write every outcome to this file")
    parser.add_argument("--known-gaps", type=Path, help="file of accepted '<outcome> <id>' lines")
    parser.add_argument("--counts-only", action="store_true", help="never name a case, for a hidden set")
    parser.add_argument("--min-caught", type=int, default=0)
    parser.add_argument("--max-false-blocks", type=int)
    args = parser.parse_args(argv)
    if args.counts_only and (args.json or args.known_gaps):
        parser.error("--json and --known-gaps name cases, so they cannot combine with --counts-only")
    if not shutil.which("git"):
        parser.error("git is required")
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
        known = {line for line in args.known_gaps.read_text(encoding="utf-8").splitlines()
                 if line and not line.startswith("#")}
        gaps = {f"{outcome} {case['id']}" for case, (outcome, _) in results if outcome != "right"}
        for line in sorted(gaps - known):
            print(f"NEW GAP: {line}")
        for line in sorted(known - gaps):
            print(f"NO LONGER A GAP, remove it from {args.known_gaps}: {line}")
        failed = failed or gaps != known
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
