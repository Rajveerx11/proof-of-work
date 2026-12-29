"""Coverage-delta check: a suite can pass while quietly covering far less than before.

Baseline lives in .proofofwork/baseline.json. A material drop while tests still pass is
a BLOCK — that's the shape of gutted-but-green tests.
"""
from __future__ import annotations

import json
import math
import os
from contextlib import suppress
from uuid import uuid4

from ...types import Finding, Severity, TestResult

_BASELINE = os.path.join(".proofofwork", "baseline.json")


def baseline_path(root: str, *, staged: bool = False) -> str:
    if staged:
        from ..gitdiff import _git
        return os.path.abspath(os.path.join(root, _git(root, "rev-parse", "--git-path",
                                                       "proofofwork/baseline.json").strip()))
    return os.path.join(root, _BASELINE)


def _committed(root: str, ref: str) -> str:
    """Name the baseline object in a commit, or return "" when the commit has none.

    Raises GitError when Git cannot say. A listing stays distinguishable from a failure. An
    object lookup does not: it fails the same way for an absent path, a damaged object and a
    timeout. A symlink or directory also raises: its content is not a reviewed floor.

    The baseline at the repository top applies first, then one committed under `root`.
    """
    from ..gitdiff import GitError, _git
    path = ".proofofwork/baseline.json"
    for options, name in ((["--full-tree"], path), ([], "./" + path)):
        # A linked parent hides whatever it points to, so the path below it only looks absent.
        parent = _git(root, "ls-tree", "-z", *options, ref, "--", ".proofofwork")
        if parent and not parent.startswith("040000 tree "):
            raise GitError("committed .proofofwork is not a directory; "
                           "its coverage baseline is not a regular file")
        entry = _git(root, "ls-tree", "-z", *options, ref, "--", path)
        if entry and not entry.startswith(("100644 blob ", "100755 blob ")):
            raise GitError("committed coverage baseline is not a regular file")
        if entry:
            return f"{ref}:{name}"
    return ""


def baseline_exists(root: str, *, staged: bool = False,
                    base_ref: str | None = None) -> bool:
    if base_ref is not None:
        return bool(_committed(root, base_ref))
    if staged and _committed(root, "HEAD"):
        return True
    return os.path.lexists(baseline_path(root, staged=staged))


METRIC = "project-lines-v1"


def coverage_identity(tests: TestResult) -> list[str]:
    frameworks = tests.framework.split("+")
    if any(f not in {"pytest", "vitest", "jest"} for f in frameworks):
        return []
    return sorted({"python" if f == "pytest" else "js" for f in frameworks})


def _valid_floors(data: dict) -> bool:
    if "floors" not in data:
        return True  # Existing baselines use the scalar for every listed language.
    floors = data["floors"]
    return (isinstance(floors, dict) and bool(floors) and sorted(floors) == data.get("languages")
            and all(valid_coverage(value) for value in floors.values())
            and valid_coverage(data.get("coverage")) and min(floors.values()) == data["coverage"])


def read_baseline_metadata(root: str, *, staged: bool = False,
                           base_ref: str | None = None, local_only: bool = False) -> dict | None:
    """None means absent or malformed. GitError means a committed baseline could not be read."""
    from ..gitdiff import _git
    ref = base_ref if base_ref is not None else "HEAD" if staged and not local_only else None
    content = None
    if ref is not None:
        if name := _committed(root, ref):
            content = _git(root, "show", name)
        elif base_ref is not None:
            return None
    try:
        if content is None:
            with open(baseline_path(root, staged=staged), encoding="utf-8") as f:
                content = f.read()
        data = json.loads(content)
        return data if isinstance(data, dict) and _valid_floors(data) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def read_baseline(root: str, *, staged: bool = False,
                  base_ref: str | None = None) -> float | None:
    data = read_baseline_metadata(root, staged=staged, base_ref=base_ref)
    value = data.get("coverage") if isinstance(data, dict) else None
    return float(value) if valid_coverage(value) else None


def valid_coverage(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= 100 and math.isfinite(value))


def write_baseline(root: str, coverage: float, *, staged: bool = False,
                   identity: list[str] | None = None, floors: dict[str, float] | None = None,
                   created: list | None = None) -> dict:
    """Create a baseline. `created` receives its path, inode and content, which a caller needs to undo it."""
    if not valid_coverage(coverage):
        raise ValueError("coverage must be a finite percentage between 0 and 100")
    if identity is not None and identity not in (["python"], ["js"], ["js", "python"]):
        raise ValueError("coverage identity must be a sorted supported language family list")
    data = {"coverage": coverage}
    if identity is not None:
        data.update(metric=METRIC, languages=identity)
    if floors is not None:
        data["floors"] = floors
        if not _valid_floors(data):
            raise ValueError("coverage floors must match the languages and minimum coverage")
    path = baseline_path(root, staged=staged)
    directory = os.path.dirname(path)
    if os.path.islink(directory):
        raise ValueError("coverage baseline directory must not be a symlink")
    os.makedirs(directory, exist_ok=True)
    temporary = f"{path}.{uuid4().hex}.tmp"
    try:
        with open(temporary, "x", encoding="utf-8") as f:
            json.dump(data, f)
        if created is not None:
            created.append((path, os.stat(temporary).st_ino, data))
        # A link appears complete or not at all, and never replaces a baseline, not even a malformed one.
        os.link(temporary, path)
    finally:
        with suppress(OSError):
            os.unlink(temporary)
    return data


def coverage_findings(tests: TestResult, baseline: float | None, *,
                      threshold: float = 2.0, require_coverage: bool = False) -> list[Finding]:
    # Legacy callers keep their informational missing-coverage behavior.
    if require_coverage:
        if not valid_coverage(threshold):
            return [Finding("coverage-policy-invalid", Severity.BLOCK,
                            "coverage threshold must be a finite percentage between 0 and 100")]
        if not coverage_identity(tests):
            return [Finding("coverage-incomparable", Severity.BLOCK,
                            "required coverage has no supported metric/language identity")]
        values = [tests.coverage]
        if "+" in tests.framework:
            values.append(tests.js_coverage)
        if any(v is not None and not valid_coverage(v) for v in values):
            return [Finding("coverage-invalid", Severity.BLOCK,
                            "required coverage must be a finite percentage between 0 and 100")]
        if any(v is None for v in values):
            return [Finding("coverage-unavailable", Severity.BLOCK,
                            "fresh coverage required for every executed language suite")]
        if baseline is None:
            return [Finding("coverage-baseline-missing", Severity.BLOCK,
                            "no trusted coverage baseline; bootstrap on a reviewed tree")]
        if not valid_coverage(baseline):
            return [Finding("coverage-baseline-invalid", Severity.BLOCK,
                            "trusted coverage baseline must be a finite percentage between 0 and 100")]
        return [Finding("coverage-drop", Severity.BLOCK,
                        f"tests pass but coverage fell {baseline - value:.1f} pts "
                        f"({baseline:.1f}% -> {value:.1f}%), over {threshold} threshold",
                        evidence=f"baseline={baseline} current={value}")
                for value in values if tests.passed is True and baseline - value > threshold]
    if tests.coverage is not None and not valid_coverage(tests.coverage):
        return [Finding(rule="coverage-invalid", severity=Severity.BLOCK,
                        message="measured coverage must be a finite percentage between 0 and 100")]
    if baseline is not None and not valid_coverage(baseline):
        return [Finding(rule="coverage-baseline-invalid", severity=Severity.BLOCK,
                        message="coverage baseline must be a finite percentage between 0 and 100")]
    if baseline is None:
        return [Finding(
            rule="coverage-baseline-missing",
            severity=Severity.BLOCK if tests.passed is True and tests.coverage is not None
            else Severity.INFO,
            message=("no coverage baseline recorded; run with --update-baseline after passing "
                     "tests to bootstrap one" if tests.coverage is not None
                     else "coverage unavailable; no coverage baseline recorded or enforced"))]

    if tests.passed is True and tests.coverage is None:
        return [Finding(rule="coverage-unavailable", severity=Severity.INFO,
                        message="coverage unavailable; baseline comparison not enforced")]

    if (tests.passed is True and tests.coverage is not None
            and (baseline - tests.coverage) > threshold):
        return [Finding(
            rule="coverage-drop", severity=Severity.BLOCK,
            message=(f"tests pass but coverage fell {baseline - tests.coverage:.1f} pts "
                     f"({baseline:.1f}% -> {tests.coverage:.1f}%), over {threshold} threshold"),
            evidence=f"baseline={baseline} current={tests.coverage}")]

    return []
