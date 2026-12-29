"""The one engine every surface calls. Facts decide the verdict; the judge only annotates.

Flow: parse diff -> deterministic detector checks -> re-run real tests -> coverage delta
-> (optional) mutation -> (optional) advisory judge -> decide on facts -> log tamper-evidently.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from .core import budget
from .core.budget import BudgetExceeded
from .core.gitdiff import _Budget, _reparse, git_budget, own_trees, regular_chunks
from .core.runner import test_python as project_interpreter
from .core.sandbox import RequiredCommands, SandboxError
from .types import Diff, Finding, MutationResult, Severity, TestResult, Verdict

_PREPARATION_SECONDS = 300
_SNAPSHOT_BYTES = 2 * 1024**3
_SNAPSHOT_FILES = 250_000
_DEPENDENCY_BYTES = 2 * 1024**3
_DEPENDENCY_FILES = 250_000
_INPUT_BYTES = 32 * 1024**2
_INPUT_LINES = 1_000_000

DEFAULT_DB = ".proofofwork/log.db"


class _DependencyUnavailable(ValueError):
    """Installed dependencies cannot be supplied to an execution snapshot."""


def _changeset_sha(diff) -> str:
    h = hashlib.sha256()
    for commit in (diff.base_commit, diff.comparison_commit, diff.candidate_commit):
        h.update(commit.encode("utf-8", "surrogateescape"))
        h.update(b"\0")
    for f in diff.files:
        h.update(f.old_path.encode("utf-8", "surrogateescape"))
        h.update(b"\0")
        h.update(f.status.encode())
        h.update(b"\0")
        h.update(f.path.encode("utf-8", "surrogateescape"))
        h.update(b"\0")
        for line in f.added:
            h.update(b"+" + line.encode("utf-8", "replace") + b"\n")
        for line in f.removed:
            h.update(b"-" + line.encode("utf-8", "replace") + b"\n")
    return h.hexdigest()


def _capture_coverage_baseline(root: str, diff: Diff, base_ref: str,
                               staged: bool) -> tuple[bool, float | None, dict | None]:
    """Snapshot policy inputs before any candidate-controlled code can execute.

    Ordinary HEAD is the documented trusted-local mode. Explicit bases and staged
    HEAD use the collector's immutable commit. Staged metadata is a fallback only
    when that commit has no baseline; never re-resolve HEAD after this decision.
    Empty commits retain local reads for synthetic Diff/non-Git test callers.
    """
    from .core.detector.coverage_delta import (
        baseline_exists,
        baseline_path,
        read_baseline_metadata,
        valid_coverage,
    )

    baseline_base = diff.base_commit if staged or base_ref != "HEAD" else None
    existing = False
    metadata = None
    if baseline_base:
        existing = baseline_exists(root, base_ref=baseline_base)
        metadata = read_baseline_metadata(root, base_ref=baseline_base) if existing else None
    if not baseline_base or (staged and not existing):
        existing = os.path.lexists(baseline_path(root, staged=staged))
        metadata = read_baseline_metadata(root, staged=staged, local_only=True) if existing else None
    if not baseline_base and not staged and not existing and diff.base_commit:
        # A deleted committed floor is not permission to opt out in local HEAD mode.
        # Keep the local value missing: required mode must restore/review the floor.
        existing = baseline_exists(root, base_ref=diff.base_commit)
    value = metadata.get("coverage") if metadata is not None else None
    return existing, float(value) if valid_coverage(value) else None, metadata


def _execution_languages(diff: Diff) -> set[str]:
    """Dependency and pytest configuration changes still require the Python suite.

    Keep detector classifications tied to source syntax. Old paths matter when a
    manifest is removed or renamed; unrelated/nested TOML files are not inferred.
    """
    languages = diff.languages()
    if any(path in {"pyproject.toml", "uv.lock", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
                    "setup.cfg", "tox.ini"}
           for file in diff.files for path in (file.path, file.old_path)):
        languages.add("python")
    return languages


def _reviewed_languages(root: str, commit: str) -> set[str]:
    """Discover built-in suites under the checked directory in the policy commit."""
    from .core import pytest_config
    from .core.gitdiff import _git, _test_discovery
    from .core.js_scripts import UnknownScript
    from .core.runner import _js_frameworks

    prefix = _git(root, "rev-parse", "--show-prefix").strip()
    paths = _git(root, "ls-tree", "-r", "--full-tree", "--name-only", "-z", commit).split("\0")
    languages = set()
    if (any(path.startswith(prefix) and _test_discovery(path) == "python" for path in paths)
            or pytest_config.find(root, commit, paths, prefix)[2]):
        languages.add("python")
    if prefix + "package.json" in paths:
        package = json.loads(_git(root, "show", f"{commit}:{prefix}package.json"))
        try:
            found = bool(_js_frameworks(None, package))
        except UnknownScript:  # there is a suite, and running it will say what is unclear
            found = True
        if found:
            languages.add("js")
    return languages


class _CandidateCommands(RequiredCommands):
    """Keep the candidate node outcomes before the runner cleans up its private report."""

    prefix = ""
    outcomes = None

    def run(self, *args, **kwargs):
        from .core.runner import _REPORT_PATH, _load_record, repository_tests

        output = super().run(*args, **kwargs)
        path = (kwargs.get("env") or {}).get(_REPORT_PATH)
        if path and (record := _load_record(path)):
            self.outcomes = repository_tests(record, kwargs["cwd"], self.prefix)
        return output


def _missing_test_evidence(tests: TestResult) -> bool:
    """Only a selected runner can leave an unknown outcome. Zero tests is conclusive."""
    return bool(tests.framework) and tests.passed is None


def check(root: str = ".", base_ref: str = "HEAD", *, staged: bool = False,
          run_tests: bool = True, run_mutation: bool = False, use_judge: bool = False,
          update_baseline: bool = False, db_path: str | None = None,
          coverage_drop_threshold: float = 2.0,
          extra_findings: list[Finding] | None = None,
          suite_base: str | None = None, coverage_policy: str = "required",
          integrity_policy: str = "strict", sandbox_kind: str = "local",
          sandbox_image: str | None = None, measure_base_coverage: bool = False,
          include_untracked: bool = False, replay: bool = True, suites_file: str | None = None,
          time_budget: int = budget.DEFAULT_SECONDS,
          test_python: str | None = None) -> Verdict:
    """Run the full gate against a changeset and return a fact-based Verdict."""
    interpreter = project_interpreter.set(test_python)
    try:
        with budget.limit(time_budget):
            return _check(root, base_ref, staged, run_tests, run_mutation, use_judge,
                          update_baseline, db_path, coverage_drop_threshold, extra_findings,
                          suite_base, coverage_policy, integrity_policy, sandbox_kind,
                          sandbox_image, measure_base_coverage, include_untracked, replay, suites_file)
    except (BudgetExceeded, KeyboardInterrupt) as exc:
        detail = str(exc) or "check interrupted; rerun to obtain complete evidence"
        return Verdict(passed=False, reasons=[detail], tool_error=detail,
                       coverage_policy=coverage_policy, integrity_policy=integrity_policy,
                       execution_mode="trusted-local" if run_tests else "detector-only",
                       coverage_status="not-verified" if run_tests else "not-run")
    finally:
        project_interpreter.reset(interpreter)


def _check(root, base_ref, staged, run_tests, run_mutation, use_judge, update_baseline,
           db_path, coverage_drop_threshold, extra_findings, suite_base, coverage_policy,
           integrity_policy, sandbox_kind, sandbox_image, measure_base_coverage,
           include_untracked, replay, suites_file):
    from .core.detector import ALL_CHECKS, environment, policy, retention
    from .core.gitdiff import GitError, _git, collect_diff
    from .core.runner import python_environment

    root = os.path.abspath(root)
    if integrity_policy not in ("strict", "advisory"):
        detail = "integrity policy must be 'strict' or 'advisory'"
        return Verdict(passed=False, reasons=[f"BLOCK integrity-policy-invalid: {detail}"],
                       findings=[Finding("integrity-policy-invalid", Severity.BLOCK, detail)],
                       coverage_policy=coverage_policy, integrity_policy=integrity_policy)
    if sandbox_kind != "local" or sandbox_image is not None:
        detail = ("Docker backend is experimental and not integrated with gate runners; "
                  "isolated execution is unavailable; refusing local fallback")
        return Verdict(passed=False, reasons=[f"BLOCK isolation-unavailable: {detail}"],
                       findings=[Finding("isolation-unavailable", Severity.BLOCK, detail)],
                       coverage_policy=coverage_policy, integrity_policy=integrity_policy,
                       execution_mode="unavailable")
    execution_mode = "trusted-local" if run_tests else "detector-only"
    coverage_status = "not-verified" if run_tests else "not-run"
    if coverage_policy not in ("required", "test-only"):
        detail = "coverage policy must be 'required' or 'test-only'"
        return Verdict(passed=False, reasons=[f"BLOCK coverage-policy-invalid: {detail}"],
                       findings=[Finding("coverage-policy-invalid", Severity.BLOCK, detail)],
                       coverage_policy=coverage_policy, integrity_policy=integrity_policy,
                       execution_mode=execution_mode, coverage_status=coverage_status)

    try:
        diff = collect_diff(root, base_ref, staged=staged,
                            **({"include_untracked": True} if include_untracked else {}))
        if db_path is None:
            # Staged checks may not add log files to the working tree. An explicit
            # --db path is caller-requested output and is used unchanged.
            db_path = (os.path.join(root, _git(root, "rev-parse", "--git-path",
                                                  "proofofwork/log.db").strip())
                       if staged else os.path.join(root, DEFAULT_DB))
    except BudgetExceeded:
        raise
    except Exception as exc:  # noqa: BLE001 - git failures must not become empty passing diffs
        detail = f"cannot collect git diff: {exc}"
        return Verdict(passed=False, reasons=[f"BLOCK git-diff: {detail}"],
                       tool_error=detail,
                       findings=[Finding("git-diff", Severity.BLOCK, detail)],
                       coverage_policy=coverage_policy, integrity_policy=integrity_policy,
                       execution_mode=execution_mode, coverage_status=coverage_status)

    budget.checkpoint()
    execution_languages = _execution_languages(diff)
    discover = not execution_languages
    findings: list[Finding] = list(extra_findings or ())
    tests = TestResult()
    existing_baseline = False
    coverage_baseline = None
    baseline_metadata = None
    execution_allowed = True
    bootstrap_coverage = None
    baseline_source = ""
    measured_base = None
    baseline_measurements = {}
    python_environments = {}
    tool_error = ""
    if diff.diverged_paths:
        execution_allowed = False
        tool_error = (f"both the branch and --base changed {diff.diverged_paths[0]!r} differently; "
                      "merge or rebase onto --base to verify the combined changes")
        findings.append(Finding("diverged-path", Severity.BLOCK, tool_error))
    elif diff.comparison_commit != diff.base_commit:
        findings.append(Finding("branch-only", Severity.INFO,
                                "checked branch changes only; check the proposed merge separately"))
    try:
        existing_baseline, coverage_baseline, baseline_metadata = _capture_coverage_baseline(
            root, diff, base_ref, staged)
        # A trusted floor requires its suites even for workflow/docs-only diffs.
        # Union, not replacement: newly changed language families remain required.
        if coverage_policy == "required" and baseline_metadata is not None:
            from .core.detector.coverage_delta import METRIC
            families = baseline_metadata.get("languages")
            if (baseline_metadata.get("metric") == METRIC
                    and families in (["python"], ["js"], ["js", "python"])):
                execution_languages.update(families)
                baseline_measurements = baseline_metadata.get("floors", {})
    except Exception as exc:  # noqa: BLE001 - policy capture failures cannot permit an opt-out
        if isinstance(exc, GitError):
            tool_error = str(exc)
        execution_allowed = False
        findings.append(Finding("coverage-baseline-error", Severity.BLOCK, str(exc)))
    if coverage_policy == "test-only":
        findings.append(Finding("coverage-opt-out", Severity.INFO,
                                "explicit test-only policy: coverage NOT verified"))
        if existing_baseline:
            execution_allowed = False
            findings.append(Finding("coverage-policy-bypass", Severity.BLOCK,
                                    "test-only cannot bypass an existing trusted coverage baseline"))
        if update_baseline:
            execution_allowed = False
            findings.append(Finding("baseline-bootstrap-error", Severity.BLOCK,
                                    "test-only cannot bootstrap a coverage baseline"))
    if update_baseline and base_ref != "HEAD":
        execution_allowed = False
        findings.append(Finding("baseline-bootstrap-error", Severity.BLOCK,
                                "bootstrap is local-only; explicit-base comparisons require a reviewed committed floor"))
    if update_baseline and not run_tests:
        findings.append(Finding("baseline-bootstrap-error", Severity.BLOCK,
                                "--update-baseline requires a successful test run"))

    if measure_base_coverage and (staged or update_baseline or not run_tests
                                  or coverage_policy != "required"):
        execution_allowed = False
        findings.append(Finding("coverage-policy-invalid", Severity.BLOCK,
                                "base measurement requires required coverage and tests; "
                                "it cannot combine with staged/bootstrap/test-only modes"))

    # Freeze configured policy and its secondary baseline restrictions before detectors.
    configured = suites_file is not None or suite_base is not None
    suites = None
    commit = ""
    try:
        from .core.suites import configured_mode
        configured = configured or configured_mode(
            root, staged=staged, policy_commit=diff.base_commit,
            candidate_commit=diff.candidate_commit,
            changed_paths=[path for f in diff.files for path in (f.path, f.old_path) if path])
        if discover and not configured and run_tests and execution_allowed and diff.base_commit:
            execution_languages.update(_reviewed_languages(root, diff.base_commit))
    except Exception as exc:  # noqa: BLE001 - config discovery failures cannot select fallback
        tool_error = f"cannot discover reviewed suites: {exc}"
        execution_allowed = False
        findings.append(Finding("suite-config-error", Severity.BLOCK, str(exc)))
    if configured:
        tests = TestResult(framework="configured", evidence="exit-code")
        reviewed_suites = None
        try:
            from .core.suites import check_coverage_policy, load_suites, load_suites_file
            if suites_file is not None:
                reviewed_suites = load_suites_file(suites_file)
            elif not suite_base:
                raise ValueError("configured suites require explicit --suite-base REF")
            else:
                # A shared ref must still mean the commit pinned before diff collection.
                pinned = {base_ref: diff.base_commit, "HEAD": diff.candidate_commit}
                commit, reviewed_suites = load_suites(root, pinned.get(suite_base, suite_base))
            tests.suite_base = commit
            tests.required_suites = [suite["id"] for suite in reviewed_suites]
            if existing_baseline:
                raise ValueError("trusted coverage baseline exists; configured coverage is unsupported")
            check_coverage_policy(root, commit, base_ref=diff.base_commit or base_ref,
                                  staged=staged, candidate_commit=diff.candidate_commit,
                                  update_baseline=update_baseline)
            if coverage_policy != "test-only":
                raise ValueError("configured exit-code suites require explicit coverage_policy='test-only'; "
                                 "required coverage is unsupported")
            if not run_tests:
                raise ValueError("all configured suites are required; --no-tests is unsupported")
            suites = reviewed_suites
        except Exception as exc:  # noqa: BLE001 - fail closed
            if reviewed_suites is None or isinstance(exc, GitError):
                tool_error = f"cannot load configured suites: {exc}"
            findings.append(Finding("suite-config-error", Severity.BLOCK, str(exc)))

    budget.checkpoint()
    if measure_base_coverage and configured:
        execution_allowed = False
        findings.append(Finding("coverage-policy-invalid", Severity.BLOCK,
                                "base measurement does not support configured exit-code suites"))
    if existing_baseline:
        baseline_source = (diff.base_commit if staged or base_ref != "HEAD" else "trusted-local")
    elif measure_base_coverage and execution_allowed:
        try:
            from .core.detector.coverage_delta import coverage_identity, valid_coverage
            # Measure before candidate detectors/tests can alter dependencies or policy inputs.
            if "python" in execution_languages:
                python_environments["base"] = python_environment(base=True)
            measured_base = _measure_base(root, diff.base_commit, execution_languages)
            values = [measured_base.coverage]
            if "+" in measured_base.framework:
                values.append(measured_base.js_coverage)
            if (not measured_base.ran or measured_base.passed is not True
                    or not coverage_identity(measured_base)
                    or not all(valid_coverage(value) for value in values)):
                if _missing_test_evidence(measured_base) or measured_base.passed is True:
                    raise SandboxError("incomplete base evidence; check tests and coverage tools, "
                                       "then rerun: " + measured_base.raw)
                raise ValueError("frozen base requires passing suites with complete valid coverage: "
                                 + measured_base.raw)
            coverage_baseline = min(values)
            baseline_measurements = _coverage_measurements(measured_base)
            baseline_source = "measured:" + diff.base_commit
        except Exception as exc:  # noqa: BLE001 - an unmeasurable base never permits fallback
            if isinstance(exc, (GitError, _DependencyUnavailable, SandboxError, OSError)):
                tool_error = str(exc)
            execution_allowed = False
            findings.append(Finding("coverage-base-unavailable", Severity.BLOCK, str(exc)))

    detector_start = len(findings)
    modules = {}
    if diff.comparison_commit and execution_allowed:
        try:
            with git_budget(120):
                findings.extend(policy.check(diff, root) + environment.inspect(diff, root))
                modules = retention.inspect(diff, root)
        except Exception as exc:  # noqa: BLE001 - unreadable inputs cannot establish integrity
            execution_allowed = False
            tool_error = f"cannot compare integrity evidence; check changed files and retry: {exc}"
            findings.append(Finding("integrity-analysis-incomplete", Severity.BLOCK, tool_error))

    for check_fn in ALL_CHECKS:
        budget.checkpoint()
        try:
            findings.extend(check_fn(diff, root))
        except Exception as e:  # noqa: BLE001 - a broken check must never crash the gate
            findings.append(Finding(rule=f"check-error:{getattr(check_fn, '__name__', '?')}",
                                    severity=Severity.BLOCK, message=str(e)))

    detector_end = len(findings)

    # Learned rules (grown by the self-improving loop) run alongside the built-ins but stay
    # out of ALL_CHECKS so that set remains the fixed, human-authored core.
    try:
        from .core.detector import learned
        findings.extend(learned.check(diff, root))
    except Exception as e:  # noqa: BLE001 - broken learned checks must fail closed
        findings.append(Finding(rule="check-error:learned", severity=Severity.BLOCK,
                                message=str(e)))

    budget.checkpoint()
    if configured and suites is not None and execution_allowed:
        try:
            tests = _run_configured_tests(root, suites, commit, staged=staged,
                                          candidate_commit=diff.candidate_commit)
            for item in tests.suites:
                if item["outcome"] not in ("passed", "failed"):
                    tool_error = (f"required suite {item['id']} {item['outcome']}; "
                                  "check prerequisites and timeout, then rerun")
                    findings.append(Finding("suite-incomplete", Severity.BLOCK, tool_error))
                    break
            findings.append(Finding(
                "configured-evidence-scope", Severity.INFO,
                "reviewed commands provide exit-code test-execution evidence only; "
                "coverage and whole-candidate/launcher attestation are unsupported"))
        except Exception as exc:  # noqa: BLE001 - fail closed
            if isinstance(exc, (GitError, _DependencyUnavailable, SandboxError, OSError)):
                tool_error = str(exc)
            else:
                tool_error = f"cannot run configured suites; check the environment and rerun: {exc}"
            findings.append(Finding("suite-config-error", Severity.BLOCK, str(exc)))
    if run_tests and not configured and execution_allowed:
        from .core.detector.coverage_delta import (
            METRIC,
            baseline_path,
            coverage_findings,
            coverage_identity,
            valid_coverage,
            write_baseline,
        )
        from .core.runner import run_tests as _run

        try:
            commands = _CandidateCommands()
            commands.prefix = _git(root, "rev-parse", "--show-prefix").strip() if diff.comparison_commit else ""
            if "base" in python_environments:
                python_environments["candidate"] = python_environment(base=False)
                if python_environments["candidate"] != python_environments["base"]:
                    raise SandboxError("Python environment differs between base and candidate; "
                                       "use one provisioned environment with --test-python and rerun")
            coverage_args = {} if coverage_policy == "required" else {"collect_coverage": False}
            if staged:
                with _snapshot(root, diff.candidate_commit, execution_languages,
                               staged=True) as (snapshot, python_env):
                    tests = _run(commands, snapshot, execution_languages,
                                 **({"python_env": python_env} if python_env else {}), **coverage_args)
            else:
                tests = _run(commands, root, execution_languages, **coverage_args)
            if _missing_test_evidence(tests):
                tool_error = "missing test evidence; check test discovery and dependencies, then rerun"
                findings.append(Finding("incomplete-evidence", Severity.BLOCK, tool_error))
            if coverage_policy == "required":
                values = [tests.coverage]
                if "+" in tests.framework:
                    values.append(tests.js_coverage)
                complete = (tests.ran and tests.passed is True and coverage_identity(tests)
                            and all(valid_coverage(value) for value in values))
                if tests.passed is True and not complete:
                    tool_error = "incomplete coverage report; check coverage instrumentation and rerun"
                    findings.append(Finding("incomplete-evidence", Severity.BLOCK, tool_error))
                if (measured_base is not None
                        and coverage_identity(measured_base) != coverage_identity(tests)):
                    findings.append(Finding("coverage-incomparable", Severity.BLOCK,
                                            "frozen base and candidate measurement identities differ"))
                if existing_baseline and coverage_baseline is None:
                    findings.append(Finding("coverage-baseline-invalid", Severity.BLOCK,
                                            "existing coverage baseline is malformed or invalid"))
                elif existing_baseline and (baseline_metadata.get("metric") != METRIC
                                             or baseline_metadata.get("languages") != coverage_identity(tests)):
                    findings.append(Finding("coverage-incomparable", Severity.BLOCK,
                                            "trusted baseline metric/languages differ or legacy identity is missing; "
                                            "remeasure on a reviewed tree and explicitly migrate the baseline"))
                else:
                    # Only complete passing instrumentation may suppress missing-baseline
                    # during explicit bootstrap. The temporary floor is not yet trusted.
                    if update_baseline and not existing_baseline and complete:
                        bootstrap_coverage = min(values)
                    if baseline_measurements:
                        candidate_measurements = _coverage_measurements(tests)
                        for family, floor in baseline_measurements.items():
                            single = replace(tests, framework="pytest" if family == "python" else "jest",
                                             coverage=candidate_measurements.get(family), js_coverage=None)
                            findings.extend(replace(finding, message=f"{family}: {finding.message}")
                                            for finding in coverage_findings(
                                                single, floor, threshold=coverage_drop_threshold,
                                                require_coverage=True))
                    else:
                        findings.extend(coverage_findings(
                            tests, bootstrap_coverage if bootstrap_coverage is not None else coverage_baseline,
                            threshold=coverage_drop_threshold, require_coverage=True))
                if update_baseline:
                    if existing_baseline:
                        raise ValueError("coverage baseline already exists; --update-baseline is bootstrap-only")
                    if not complete:
                        raise ValueError("--update-baseline requires passing tests with all coverage metrics")
        except Exception as exc:  # noqa: BLE001 - execution and baseline errors fail closed
            if isinstance(exc, (GitError, _DependencyUnavailable, SandboxError, OSError)):
                tool_error = str(exc)
            findings.append(Finding("test-execution-error", Severity.BLOCK, str(exc)))
    replayed = {"status": "not-run"}
    # Collection always pins the comparison commit; only a diff built by hand has none.
    if (run_tests and diff.comparison_commit and not configured and execution_allowed and tests.passed is True
            and "python" in execution_languages):
        budget.checkpoint()
        if replay:
            try:
                originals = set()
                replayed, replay_findings = _replay(root, diff, staged=staged, originals=originals)
                findings.extend(replay_findings)
                if replayed["status"] == "preserved":
                    detected = findings[detector_start:detector_end]
                    with git_budget(120):
                        modules |= retention.inspect(diff, root, originals | (commands.outcomes or {}).keys())
                    findings[detector_start:detector_end] = retention.resolve(
                        detected, modules, originals, commands.outcomes)
            except Exception as exc:  # noqa: BLE001 - replay that cannot finish proves nothing
                replayed = {"status": "inconclusive", "commit": diff.comparison_commit}
                tool_error = tool_error or f"original-test replay did not finish: {exc}"
                findings.append(Finding("replay-error", Severity.BLOCK, tool_error))
        else:
            replayed = {"status": "off"}
            findings.append(Finding("replay-opt-out", Severity.INFO,
                                    "replay is off: original tests NOT checked against this change"))
    if coverage_policy == "test-only":
        # Opt-out evidence must never retain apparently verified measurement numbers.
        tests = replace(tests, coverage=None, js_coverage=None)

    mutation = MutationResult()
    if run_mutation and not tool_error:
        budget.checkpoint()
        if not execution_allowed:
            findings.append(Finding("mutation-execution-suppressed", Severity.BLOCK,
                                    "mutation cannot run when execution policy suppresses candidate commands"))
        elif staged:
            findings.append(Finding("mutation-staged-unavailable", Severity.BLOCK,
                                    "staged mutation cannot run against the index snapshot"))
        elif not run_tests:
            findings.append(Finding("mutation-tests-required", Severity.BLOCK,
                                    "detector-only checks cannot execute mutation; omit --no-tests"))
        else:
            from .core.mutation import run_mutation as _mut
            mutation = _mut(root, execution_languages)
            if mutation.ran and mutation.survived:
                findings.append(Finding(rule="mutation:survivors", severity=Severity.WARN,
                    message=f"{mutation.survived} mutant(s) survived — tests may be gutted"))

    judge_meta = None
    if use_judge and not tool_error:
        budget.checkpoint()
        from .judge import review
        judge_meta = review(diff)  # advisory ONLY — logged as metadata, never signed

    from .core.detector.integrity_policy import apply_integrity_policy
    findings = apply_integrity_policy(findings, strict=integrity_policy == "strict")
    if integrity_policy == "advisory":
        findings.append(Finding("integrity-advisory", Severity.INFO,
                                "explicit advisory integrity policy; not a human override or approval"))
    passed, reasons = _decide(findings, tests, require_tests=run_tests)
    if integrity_policy == "advisory":
        reasons.append("advisory integrity policy: high-risk warnings not escalated; no human approval claimed")
    bootstrapped = None
    if passed and update_baseline:
        budget.checkpoint()
        try:
            identity = coverage_identity(tests)
            baseline_measurements = _coverage_measurements(tests)
            payload = write_baseline(root, bootstrap_coverage, staged=staged, identity=identity,
                                     floors=baseline_measurements if len(identity) > 1 else None)
            path = baseline_path(root, staged=staged)
            bootstrapped = (path, os.stat(path).st_ino, payload)
            coverage_baseline = bootstrap_coverage
        except Exception as exc:  # noqa: BLE001 - bootstrap failures must fail closed
            findings.append(Finding("baseline-bootstrap-error", Severity.BLOCK, str(exc)))
            passed, reasons = _decide(findings, tests, require_tests=run_tests)
    if coverage_policy == "test-only" and run_tests:
        reasons.append("test-only: coverage NOT verified; no baseline comparison claimed")
    if passed and run_tests and coverage_policy == "required" and not configured:
        coverage_status = "verified"
    verdict = Verdict(passed=passed, reasons=reasons, findings=findings, tests=tests,
                      mutation=mutation, coverage_baseline=coverage_baseline, judge=judge_meta,
                      coverage_policy=coverage_policy, integrity_policy=integrity_policy,
                      execution_mode=execution_mode, coverage_status=coverage_status,
                      coverage_baseline_source=baseline_source,
                      base_commit=diff.base_commit, tool_error=tool_error,
                      comparison_commit=diff.comparison_commit, candidate_commit=diff.candidate_commit,
                      replay=replayed,
                      python_environments=python_environments,
                      coverage_baseline_measurements=baseline_measurements)

    try:  # a passing signed verdict requires a durable log record
        from .log import build_envelope, record
        budget.checkpoint()
        env = build_envelope(subject=_changeset_sha(diff), verdict=verdict)
        budget.checkpoint()
        verdict.entry_hash = record(env, db_path)
        budget.checkpoint()
    except Exception as e:  # noqa: BLE001 - never claim a signed pass without its log
        if bootstrapped is not None:
            # Do not keep a newly bootstrapped baseline after a failed gate log.
            # Only remove our own unchanged file, never a concurrently replaced one.
            path, inode, payload = bootstrapped
            try:
                with open(path, encoding="utf-8") as f:
                    unchanged = (os.fstat(f.fileno()).st_ino == inode
                                 and json.load(f) == payload)
                if unchanged:
                    os.unlink(path)
            except (OSError, ValueError):
                pass
        verdict.passed = False
        verdict.coverage_status = "not-verified" if run_tests else "not-run"
        verdict.entry_hash = ""
        if isinstance(e, BudgetExceeded):
            verdict.tool_error = str(e)
            verdict.reasons = [str(e)]
            return verdict
        verdict.tool_error = verdict.tool_error or f"cannot record verdict: {e}"
        verdict.reasons.append(f"BLOCK log-unavailable: {e}")

    return verdict


def _coverage_measurements(tests: TestResult) -> dict[str, float | None]:
    """Keep freshly measured language families separate during base comparison."""
    from .core.detector.coverage_delta import coverage_identity

    identity = coverage_identity(tests)
    if identity == ["js", "python"]:
        return {"python": tests.coverage, "js": tests.js_coverage}
    return {identity[0]: tests.coverage} if identity else {}


def _measure_base(root: str, ref: str, languages: set[str]) -> TestResult:
    """Measure an immutable base with compatible trusted installed dependencies."""
    from .core.runner import run_tests

    if not ref:
        raise ValueError("base measurement requires an immutable Git commit")
    with _snapshot(root, ref, languages, staged=False) as (snapshot, env):
        return run_tests(RequiredCommands(), snapshot, languages,
                         **({"python_env": env} if env else {}))


def _walk(root, budget, label, limit, skip=()):
    """Count directories too. Unlike os.walk, never silently skip failed scans."""
    pending = [Path(root)]
    count = 0
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                budget.remaining()
                count += 1
                if count > limit:
                    raise _DependencyUnavailable(f"{label} exceeded {limit} files; reduce the tree and retry")
                if entry.name in skip:
                    continue
                info = entry.stat(follow_symlinks=False)
                path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode) and not _reparse(info):
                    pending.append(path)
                yield path, info


def _untracked(top: str) -> set[str]:
    paths = _git_paths(top, "--others", "--exclude-standard")
    return {path for path in paths if not path.startswith(".proofofwork/")}


def _git_paths(top: str, *options: str) -> set[str]:
    from .core.gitdiff import _git
    return {path for path in _git(top, "ls-files", "-z", *options).split("\0") if path}


def _copy_worktree(top: str, snapshot: str, budget) -> None:
    """Copy tracked and new files as they are on disk, without ignored ones."""
    size = 0
    for name in sorted(_git_paths(top, "--cached") | _untracked(top)):
        source = Path(top) / name
        try:
            info = source.lstat()
        except (FileNotFoundError, NotADirectoryError):  # deleted in the work tree
            continue
        entries = [(source, info)]
        if stat.S_ISDIR(info.st_mode):  # a submodule or nested repository
            entries = _walk(source, budget, name, _SNAPSHOT_FILES, {".git"})
        for path, info in entries:
            budget.remaining()
            if stat.S_ISDIR(info.st_mode):
                continue
            size += info.st_size
            if size > _SNAPSHOT_BYTES:
                raise _DependencyUnavailable(f"work tree exceeded {_SNAPSHOT_BYTES} bytes; reduce the tree and retry")
            target = Path(snapshot) / path.relative_to(top)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target, follow_symlinks=False)


def _replay(root: str, diff: Diff, *, staged: bool, originals: set[str]) -> tuple[dict, list[Finding]]:
    """Run the original tests on the changed code, and on the original code when results need comparing."""
    from .core.gitdiff import _git, _git_with_input
    from .core.replay import is_clean, overlay, plan, regressions
    from .core.runner import repository_tests, run_original_tests

    top = _git(root, "rev-parse", "--show-toplevel").rstrip("\r\n")
    changed = {path for f in diff.files for path in (f.path, f.old_path if f.status == "R" else "") if path}
    if not staged:
        changed |= _untracked(top)
    original = plan(root, diff.comparison_commit, changed, staged=staged)
    result = {"status": "not-needed", "commit": original.commit,
              "changed_inputs": list(original.changed[:100]), "regressions": [], "runs": 0}
    if not original.changed:
        return result, []  # the suite that just passed is the original one
    if not original.restore:
        return {**result, "status": "no-original-tests"}, []

    def run(populate) -> tuple[dict | None, str]:
        result["runs"] += 1
        def fill(snapshot, budget):
            populate(snapshot, budget)
            overlay(original, snapshot)
            # Tests that ask Git for the tracked files must not get the ones that are gone.
            _git_with_input(snapshot, _git(snapshot, "ls-files", "--deleted", "-z"),
                            "update-index", "--remove", "-z", "--stdin")

        with _snapshot(root, diff.candidate_commit, {"python"}, staged=staged, populate=fill) as (snapshot, env):
            config = os.path.relpath(original.config, original.prefix or ".")
            record, output = run_original_tests(RequiredCommands(), snapshot, config, env)
            if record:
                record["tests"] = repository_tests(record, snapshot, original.prefix)
            return record, output

    def changed_code(snapshot, budget) -> None:
        tree = _proposed_tree(root, os.path.dirname(snapshot))
        _snapshot_paths(root, tree, budget)
        _git(snapshot, "read-tree", tree)
        if staged:
            _git(snapshot, "checkout-index", "--all", "--prefix=" + snapshot + os.sep)
        else:
            _copy_worktree(top, snapshot, budget)

    def original_code(snapshot, budget) -> None:
        _snapshot_paths(root, original.commit, budget)
        _git(snapshot, "checkout", original.commit, "--", ".")

    replayed, output = run(changed_code)
    if replayed is None:
        raise ValueError("the original tests left no record on the changed code: " + output[-500:])
    originals.update(node for node, outcome in replayed["tests"].items() if outcome == "passed")
    if is_clean(replayed):
        return {**result, "status": "preserved"}, []
    reference, output = run(original_code)
    if reference is None:
        raise ValueError("the original tests left no record on the original code: " + output[-500:])
    if not reference["tests"] and not reference["collection_errors"] and not replayed["tests"]:
        return {**result, "status": "no-original-tests"}, []
    if "passed" not in reference["tests"].values():
        raise ValueError("no original test passes on the original code in this environment, so there is "
                         "nothing to compare. A file that Git ignores may be missing: " + output[-500:])
    lost = regressions(reference, replayed)
    if lost:
        again, _ = run(changed_code)
        if again is None or regressions(reference, again) != lost:
            raise ValueError("original tests gave different results in two identical runs: "
                             + ", ".join(sorted(lost)[:5]))
        findings = []
        for rule, tests, problem in (
                ("replay-regression", sorted(t for t, after in lost.items() if after == "failed"),
                 "fail on the changed code"),
                ("replay-lost-test", sorted(t for t, after in lost.items() if after != "failed"),
                 "no longer run on the changed code")):
            if tests:
                findings.append(Finding(
                    rule, Severity.WARN, f"{len(tests)} original test(s) {problem}: {', '.join(tests[:5])}. "
                    "Restore the behavior, or have a person approve the change", file=tests[0].split("::")[0]))
        return {**result, "status": "regressed", "regressions": sorted(lost)[:100]}, findings
    failing = sorted(t for t, outcome in replayed["tests"].items() if outcome == "failed")
    failing += replayed["collection_errors"]
    if failing:
        if any(_dependency_input(path) for path in changed):
            raise ValueError("original tests fail before and after the change, and its dependencies changed, "
                             "so the installed packages may not fit the original code: " + ", ".join(failing[:5]))
        return {**result, "status": "preserved"}, [Finding(
            "replay-existing-failure", Severity.INFO,
            f"{len(failing)} original test(s) already failed before the change: {', '.join(failing[:5])}")]
    return {**result, "status": "preserved"}, []


def _dependency_input(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (name.startswith("requirements") or name in {
        "pyproject.toml", "uv.lock", "poetry.lock", "Pipfile", "Pipfile.lock", "setup.py", "setup.cfg",
        "pdm.lock", ".python-version", "uv.toml"})


def _check_base_dependencies(root: str, snapshot: str, languages: set[str], budget=None) -> None:
    """Refuse dependency reuse across changed inputs or unsupported workspace layouts.

    Installed dependencies remain trusted launcher inputs, not attested artifacts.
    This checks actual candidate bytes (including uncommitted changes) against the
    frozen tree. It never installs or substitutes candidate dependencies for a base
    that declares a different dependency state.
    """
    names = set()
    if languages.intersection({"js", "ts"}):
        names.update({"package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock",
                      "pnpm-lock.yaml", "pnpm-workspace.yaml", "bun.lock", "bun.lockb",
                      ".npmrc", ".yarnrc", ".yarnrc.yml", ".node-version", ".nvmrc"})

    budget = budget or _Budget(_PREPARATION_SECONDS)

    def inputs(directory):
        found = {}
        size = lines = 0
        skip = {".git", "node_modules", ".venv", "venv", "__pycache__", ".proofofwork"}
        for path, _ in _walk(directory, budget, "dependency scan", _SNAPSHOT_FILES, skip):
            if path.name in names or ("python" in languages and _dependency_input(path.name)):
                content = bytearray()
                for chunk in regular_chunks(path):
                    budget.remaining()
                    size += len(chunk)
                    lines += chunk.count(b"\n")
                    if size > _INPUT_BYTES or lines > _INPUT_LINES:
                        limit = f"{_INPUT_BYTES} bytes" if size > _INPUT_BYTES else f"{_INPUT_LINES} lines"
                        raise _DependencyUnavailable(f"dependency inputs exceeded {limit}; "
                                                     "measure the reviewed base independently")
                    content.extend(chunk)
                found[path.relative_to(directory).as_posix()] = bytes(content)
        return found

    try:
        candidate, base = inputs(root), inputs(snapshot)
    except BudgetExceeded:
        raise
    except (OSError, ValueError) as exc:
        raise _DependencyUnavailable(f"cannot read dependency inputs: {exc}; "
                                     "check file types and permissions and retry") from exc
    if candidate != base:
        raise ValueError("base dependency inputs differ from candidate; restore matching inputs "
                         "or provision the reviewed base separately and commit a reviewed coverage baseline")
    if "python" in languages:
        _validate_python_dependency_inputs(base, root, snapshot)
    if languages.intersection({"js", "ts"}):
        package = json.loads(base.get("package.json", b"{}"))
        if (package.get("workspaces") or "pnpm-workspace.yaml" in base
                or any(name.endswith("/package.json") for name in base)):
            raise ValueError("frozen-base dependency reuse does not support JS workspaces")
        for section in ("dependencies", "devDependencies", "optionalDependencies"):
            if any(str(value).startswith(("file:", "link:", "workspace:", "portal:", ".", "/"))
                   for value in package.get(section, {}).values()):
                raise ValueError("frozen-base dependency reuse does not support local JS dependencies")
        if not any(name in base for name in ("package-lock.json", "npm-shrinkwrap.json",
                                             "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb")):
            raise ValueError("frozen-base JS measurement requires a matching dependency lockfile")


def _validate_python_dependency_inputs(found: dict[str, bytes], root: str, snapshot: str) -> None:
    """Allow static root inputs shared by both runs in a provisioned environment."""
    import re
    import tomllib
    from urllib.parse import urlsplit

    python_inputs = {name: value for name, value in found.items() if _dependency_input(name)}
    for name, content in python_inputs.items():
        if name in {"pyproject.toml", "uv.lock", ".python-version"}:
            continue
        if not (name.startswith("requirements") and name.endswith(".txt") and "/" not in name):
            raise ValueError("unsupported Python dependency layout requires independent base provisioning")
        # Only registry requirements, their hashes and markers, and includes of another compared
        # file. Options, paths and substitutions can depend on bytes outside the compared manifests.
        for line in content.decode("utf-8-sig").replace("\r\n", "\n").replace("\\\n", " ").splitlines():
            requirement = re.sub(r"\s--hash=sha256:[0-9a-f]{64}\b", "", line.partition("#")[0]).strip()
            include = re.fullmatch(r"(?:-r|--requirement|-c|--constraint)[ =]\s*(?:\./)?(requirements[\w.-]*\.txt)", requirement)
            if not requirement or include and include[1] != name and include[1] in python_inputs:
                continue
            requirement = requirement.partition(";")[0].strip()  # both runs use the same interpreter
            match = re.fullmatch(r"([a-zA-Z0-9][\w.-]*)(?:\[[\w., -]+\])?"
                                 r"(?:\s*(?:===?|[<>]=?|!=|~=)\s*[\w.*+!-]+\s*(?:,|$))*", requirement)
            if (not match or match[1].lower().endswith((".tar", ".gz", ".bz2", ".xz", ".zip", ".whl"))
                    or any(os.path.lexists(os.path.join(tree, requirement)) for tree in (root, snapshot))):
                raise ValueError("local or unsupported requirements need independent base provisioning")
    if "pyproject.toml" not in python_inputs:
        if "uv.lock" in python_inputs:
            raise ValueError("uv.lock requires a matching static root pyproject.toml")
        return
    project = tomllib.loads(python_inputs["pyproject.toml"].decode("utf-8"))
    if set(project) - {"project", "build-system", "dependency-groups", "tool"}:
        raise ValueError("custom Python metadata requires independent base provisioning")

    def strings(value):
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise TypeError("static Python dependency fields must be lists of strings")
        return value

    metadata = project.get("project", {})
    if "uv.lock" in python_inputs:
        locked = tomllib.loads(python_inputs["uv.lock"].decode("utf-8"))
        if type(locked.get("version")) is not int or locked["version"] != 1:
            raise ValueError("unsupported uv lock version requires independent base provisioning")
        for package in locked.get("package", []):
            source = package.get("source", {})
            # uv writes "virtual" for a project without a build system, which it never installs.
            own_root = (source in ({"editable": "."}, {"virtual": "."}) and metadata.get("name")
                        and re.sub(r"[-_.]+", "-", package.get("name", "")).lower()
                        == re.sub(r"[-_.]+", "-", metadata["name"]).lower())
            registry = (set(source) == {"registry"}
                        and urlsplit(source["registry"]).scheme == "https")
            if not own_root and not registry:
                raise ValueError("unsupported/local uv lock source requires independent base provisioning")
            artifacts = list(package.get("wheels", []))
            if "sdist" in package:
                artifacts.append(package["sdist"])
            if any(urlsplit(artifact.get("url", "")).scheme != "https" for artifact in artifacts):
                raise ValueError("local uv lock artifacts require independent base provisioning")
    if set(strings(metadata.get("dynamic", []))) & {"dependencies", "optional-dependencies"}:
        raise ValueError("dynamic Python dependencies require independent base provisioning")
    build = project.get("build-system", {})
    tool = project.get("tool", {})
    allowed_tools = {"pytest", "ruff", "coverage", "black", "isort", "mypy", "pyright", "hatch"}
    hatch = tool.get("hatch", {})
    hatch_build = hatch.get("build", {})
    targets = hatch_build.get("targets", {})
    wheel = targets.get("wheel", {})
    if ("backend-path" in build or set(tool) - allowed_tools
            or set(hatch) - {"build"} or set(hatch_build) - {"targets"}
            or set(targets) - {"wheel"} or set(wheel) - {"packages"}):
        raise ValueError("custom/local Python dependency layouts require independent base provisioning")
    if "packages" in wheel:
        strings(wheel["packages"])
    dependencies = list(strings(metadata.get("dependencies", [])))
    dependencies.extend(strings(build.get("requires", [])))
    optional = metadata.get("optional-dependencies", {})
    if not isinstance(optional, dict):
        raise TypeError("optional Python dependencies must map group names to string lists")
    for values in optional.values():
        dependencies.extend(strings(values))
    dependencies.extend(_python_group_dependencies(project.get("dependency-groups", {})))
    for value in dependencies:
        value = value.strip()
        reference = re.match(r"^[\w.-]+\s*(?:\[[^]]+\])?\s*@\s*(\S+)", value)
        if ("$" in value or "file:" in value or value.startswith((".", "/", "~"))
                or (reference is not None and urlsplit(reference[1]).scheme
                    not in {"https", "http", "git+https", "git+ssh"})):
            raise ValueError("local/dynamic Python dependencies require independent base provisioning")


def _python_group_dependencies(groups: dict) -> list[str]:
    """Validate every PEP735 group, including normalized recursive references."""
    import re

    def normalize(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    normalized = {normalize(name): values for name, values in groups.items()}
    if len(normalized) != len(groups):
        raise ValueError("ambiguous Python dependency group names")
    active, seen, dependencies = set(), set(), []

    def include_group(name):
        if name not in normalized or name in active:
            raise ValueError("missing or cyclic Python dependency group include")
        if name in seen:
            return
        active.add(name)
        if not isinstance(normalized[name], list):
            raise TypeError("Python dependency groups must contain dependency lists")
        for entry in normalized[name]:
            if isinstance(entry, str):
                dependencies.append(entry)
            elif (isinstance(entry, dict) and set(entry) == {"include-group"}
                  and isinstance(entry["include-group"], str)):
                include_group(normalize(entry["include-group"]))
            else:
                raise ValueError("unsupported Python dependency group entry")
        active.remove(name)
        seen.add(name)

    for name in normalized:
        include_group(name)
    return dependencies


def _run_configured_tests(root: str, suites: list[dict], commit: str, *,
                          staged: bool, candidate_commit: str) -> TestResult:
    from .core.suites import run_suites

    if not staged:
        return run_suites(RequiredCommands(), root, suites, commit, source_root=root)
    # Configured commands declare their own prerequisites, including JS tools.
    with _snapshot(root, candidate_commit, {"python"}, staged=True) as (snapshot, env):
        return run_suites(RequiredCommands(), snapshot, suites, commit,
                          source_root=root, env=env)


def _snapshot_paths(root, ref, budget):
    """Bound checkout before materializing blobs. Count repeated objects per path."""
    from .core.gitdiff import _git

    listing = _git(root, "ls-tree", "--full-tree", "-r", "-z", "-l", ref)
    if listing and not listing.endswith("\0"):
        raise _DependencyUnavailable("incomplete Git snapshot listing; check the index and retry")
    if listing.count("\0") > _SNAPSHOT_FILES:
        raise _DependencyUnavailable(f"snapshot exceeded {_SNAPSHOT_FILES} files; reduce the tree and retry")
    paths = {}
    for record in listing.split("\0")[:-1]:
        budget.remaining()
        header, _, path = record.partition("\t")
        fields = header.split()
        if not path or path in paths or len(fields) != 4:
            raise _DependencyUnavailable(f"invalid snapshot entry {path!r}; check the index and retry")
        mode = fields[0]
        if mode == "160000":
            # A gitlink names a commit in another repository. Git leaves an empty directory.
            continue
        if mode not in {"100644", "100755", "120000"}:
            raise _DependencyUnavailable(f"unsupported snapshot entry {path!r}; check the index and retry")
        if fields[1] != "blob" or not fields[3].isdigit():
            raise _DependencyUnavailable(f"missing snapshot blob for {path!r}; check the tree and retry")
        paths[path] = int(fields[3])
    if sum(paths.values()) > _SNAPSHOT_BYTES:
        raise _DependencyUnavailable(f"snapshot exceeded {_SNAPSHOT_BYTES} bytes; reduce the tree and retry")
    return paths


def _links(path):
    """Every link on the way to `path`, each one inside a real directory."""
    # Windows drops `name/..` before it follows links. Other systems follow the link first.
    path = Path(os.path.abspath(path)) if os.name == "nt" else Path(path).absolute()
    folder, parts = Path(path.anchor), list(path.parts[1:])
    while parts:
        part = parts.pop(0)
        step = folder.parent if part == ".." else folder / part
        if step.is_symlink():
            yield step
            target = os.readlink(step)
            if os.name == "nt":  # it can add a prefix that makes the same path look like another one
                target = target.replace("\\\\?\\UNC\\", "\\\\").removeprefix("\\\\?\\")
            parts[:0] = Path(target).parts
        else:
            folder = step


def _project_directory(root):
    """The checked directory below the repository top, which must name the same one in every commit."""
    from .core.gitdiff import _git

    top = Path(_git(root, "rev-parse", "--show-toplevel").removesuffix("\n")).resolve()
    prefix = _git(root, "rev-parse", "--show-prefix").removesuffix("\n")  # fails when links lead nowhere
    for link in _links(root):
        if link.parent.resolve().is_relative_to(top):
            raise _DependencyUnavailable(f"{link} is a link, which another commit can point elsewhere; "
                                         "use the real directory for --root")
    return prefix


def _proposed_tree(root, directory):
    """What Git would commit. It leaves out files that are only marked with `git add --intent-to-add`."""
    from .core.gitdiff import _git, _git_with_input

    source = os.path.join(root, _git(root, "rev-parse", "--git-path", "index").removesuffix("\n"))
    index = os.path.join(directory, "index")  # Git updates the index it reads here, so use a copy
    if os.path.exists(source):
        shutil.copyfile(source, index)
    return _git_with_input(root, None, "write-tree", index=index).strip()


@contextmanager
def _snapshot(root: str, ref: str, languages: set[str], *, staged: bool, populate=None):
    """Yield `root` inside a checkout of the whole repository, with one limit for all preparation.

    `populate(snapshot, budget)` fills the checkout with something other than the index or `ref`.
    """
    from .core.gitdiff import _git

    with tempfile.TemporaryDirectory(prefix="proofofwork-snapshot-") as directory:
        directory = os.path.realpath(directory)  # Git reports real paths, and on macOS this one is a link
        snapshot = os.path.join(directory, "tree")
        created = False
        project = os.path.join(snapshot, _project_directory(root))
        own_trees.update((snapshot, project))
        try:
            with git_budget(_PREPARATION_SECONDS) as budget:
                expected = None
                if populate is None:
                    tree = _proposed_tree(root, directory) if staged else ref
                    expected = _snapshot_paths(root, tree, budget)
                options = ["--no-checkout"] if staged or populate else []
                _git(root, "worktree", "add", "--detach", *options, snapshot, ref)
                created = True
                if populate:
                    populate(snapshot, budget)
                elif staged:
                    # Tests that ask Git for the tracked files see those of the candidate.
                    _git(snapshot, "read-tree", tree)
                    _git(snapshot, "checkout-index", "--all", "--prefix=" + snapshot + os.sep)
                if not os.path.isdir(project):
                    raise _DependencyUnavailable("the checked directory is not in the commit; check --root and retry")
                if link := next(_links(project), None):
                    raise _DependencyUnavailable(f"{os.path.relpath(link, snapshot)} is a link in the commit; "
                                                 "use the real directory for --root")
                _prepare_staged_dependencies(root, snapshot, languages, project=project, expected=expected,
                                             budget=budget, base=not staged and populate is None)
                env = _staged_python_env(root, project, directory) if "python" in languages else None
            yield project, env
        finally:
            own_trees.difference_update((snapshot, project))
            if created or os.path.isfile(os.path.join(snapshot, ".git")):
                try:
                    _git(root, "worktree", "remove", "--force", snapshot)
                except RuntimeError as remove_error:
                    shutil.rmtree(snapshot, ignore_errors=True)
                    try:
                        _git(root, "worktree", "remove", "--force", snapshot)
                    except RuntimeError:
                        raise remove_error


def _staged_python_env(root: str, snapshot: str, directory: str) -> dict[str, str]:
    """Prefer the index tree and discard inherited worktree/editable import paths."""
    bootstrap = Path(directory) / "python-bootstrap"
    bootstrap.mkdir()
    (bootstrap / "sitecustomize.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        f"source = Path({root!r}).resolve()\n"
        "prefix = Path(sys.prefix).resolve()\n"
        "sys.path[:] = [p for p in sys.path if not ("
        "Path(p).resolve().is_relative_to(source) and "
        "not Path(p).resolve().is_relative_to(prefix))]\n"
        "def maps_source(module):\n"
        "    paths = list(getattr(module, 'MAPPING', {}).values())\n"
        "    paths.extend(p for values in getattr(module, 'NAMESPACES', {}).values() "
        "for p in values)\n"
        "    return any(Path(p).resolve().is_relative_to(source) for p in paths)\n"
        "def points_to_source(finder):\n"
        "    module = sys.modules.get(getattr(finder, '__module__', ''))\n"
        "    return (getattr(module, '__name__', '').startswith('__editable__') "
        "and maps_source(module))\n"
        "own_placeholders = {getattr(module, 'PATH_PLACEHOLDER', None) "
        "for module in list(sys.modules.values()) "
        "if getattr(module, '__name__', '').startswith('__editable__') "
        "and maps_source(module)}\n"
        "own_placeholders.discard(None)\n"
        "sys.path[:] = [p for p in sys.path if p not in own_placeholders]\n"
        "for p in own_placeholders: sys.path_importer_cache.pop(p, None)\n"
        "sys.meta_path[:] = [finder for finder in sys.meta_path "
        "if not points_to_source(finder)]\n"
        "sys.path_hooks[:] = [hook for hook in sys.path_hooks "
        "if not points_to_source(hook)]\n",
        encoding="utf-8",
    )
    return {"PYTHONPATH": os.pathsep.join((str(bootstrap), str(Path(snapshot) / "src"), snapshot)),
            "PYTHONNOUSERSITE": "1"}


def _safe_link(path, info, root, label, *, packages=None):
    """Snapshot fixtures may dangle. Installed package links must resolve after relocation."""
    if stat.S_ISLNK(info.st_mode):
        target = os.readlink(path)
        if not os.path.isabs(target) and not os.path.splitdrive(target)[0]:
            try:
                resolved = path.resolve(strict=packages is not None)
                if resolved.is_relative_to(root):
                    if packages is None:
                        return target
                    # npm links workspaces to package directories outside node_modules.
                    if resolved not in path.parents and (
                        resolved.is_relative_to(packages) or (resolved / "package.json").is_file()
                    ):
                        return target
            except (OSError, RuntimeError):
                pass
    elif not _reparse(info) and (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        return None
    raise _DependencyUnavailable(f"{label} or unsupported file: {path}; use regular files or internal links")


def _check_short_files(root, paths):
    """Only checkout conversions can explain a file shorter than its blob."""
    from .core.gitdiff import _git, _git_with_input

    top = _git(root, "rev-parse", "--show-toplevel").removesuffix("\n")
    attrs = ("working-tree-encoding", "filter")
    output = _git_with_input(top, "\0".join(paths) + "\0", "check-attr", "--cached", "-z", "--stdin", *attrs)
    if not output.endswith("\0") or output.count("\0") != len(paths) * len(attrs) * 3:
        raise _DependencyUnavailable("incomplete Git attributes; check the index and retry")
    fields = iter(output.split("\0"))
    for path in paths:
        converted = False
        for attr in attrs:
            if next(fields) != path or next(fields) != attr:
                raise _DependencyUnavailable(f"incomplete Git attributes for {path!r}; check the index and retry")
            value = next(fields)
            if value and value not in {"unspecified", "unset", "set"}:
                converted = True
        if not converted:
            raise _DependencyUnavailable(f"incomplete checkout of {path!r}; "
                                         "check Git filters and free space and retry")


def _prepare_staged_dependencies(root: str, snapshot: str, languages: set[str], *, project=None,
                                 expected=None, budget=None, base=False) -> None:
    """Check the actual checkout, then add only compatible installed dependencies."""
    budget = budget or _Budget(_PREPARATION_SECONDS)
    project = project or snapshot
    tree = Path(snapshot).resolve()
    size = 0
    short = []
    links = []
    link_error = "staged snapshot link escapes snapshot"
    try:
        if expected is None:
            tree.mkdir(exist_ok=True)
        for path, info in _walk(tree, budget, "snapshot", _SNAPSHOT_FILES):
            if _safe_link(path, info, tree, link_error) is not None:
                links.append((path, info))
            if stat.S_ISDIR(info.st_mode):
                continue
            size += info.st_size
            if size > _SNAPSHOT_BYTES:
                raise _DependencyUnavailable(f"snapshot exceeded {_SNAPSHOT_BYTES} bytes; reduce the tree and retry")
            if expected is not None:
                name = path.relative_to(tree).as_posix()
                length = expected.pop(name, 0)
                if stat.S_ISREG(info.st_mode) and info.st_size < length:
                    short.append(name)
    except BudgetExceeded:
        raise
    except OSError as exc:
        raise _DependencyUnavailable(f"cannot inspect snapshot: {exc}; check permissions and retry") from exc
    if expected:
        raise _DependencyUnavailable(f"incomplete snapshot, missing {min(expected)!r}; "
                                     "check sparse checkout and skip-worktree entries and retry")
    if short:
        _check_short_files(snapshot if base else root, short)
    if base:
        _check_base_dependencies(root, project, languages, budget)
    if languages.intersection({"js", "ts"}):
        _copy_packages(root, project, budget)
        # Previously dangling links can now traverse newly installed package links.
        for path, info in links:
            budget.remaining()
            _safe_link(path, info, tree, link_error)


def _copy_packages(root, snapshot, budget):
    from .core.gitdiff import _git

    packages = Path(root).resolve() / "node_modules"
    try:
        info = packages.lstat()
        if not stat.S_ISDIR(info.st_mode) or _reparse(info):
            raise _DependencyUnavailable("staged JS tests require installed, ignored node_modules")
        _git(root, "check-ignore", "--quiet", "--", "node_modules")
    except BudgetExceeded:
        raise
    except (OSError, RuntimeError) as exc:
        raise _DependencyUnavailable("staged JS tests require installed, ignored node_modules; "
                                     f"check the installation and .gitignore: {exc}") from exc

    destination = Path(snapshot).resolve() / "node_modules"
    links = []
    size = 0
    try:
        destination.mkdir()
        for path, info in _walk(packages, budget, "node_modules", _DEPENDENCY_FILES):
            target = destination / path.relative_to(packages)
            link = _safe_link(path, info, packages.parent, "node_modules link escapes installed dependencies",
                              packages=packages)
            if stat.S_ISDIR(info.st_mode):
                target.mkdir()
                continue
            size += info.st_size
            if size > _DEPENDENCY_BYTES:
                raise _DependencyUnavailable(f"node_modules exceeded {_DEPENDENCY_BYTES} bytes; "
                                             "prune unused packages and retry")
            if link is not None:
                target.symlink_to(link, target_is_directory=path.is_dir())
                links.append(target)
                continue
            with target.open("xb") as output:
                for chunk in regular_chunks(path):
                    budget.remaining()
                    if output.tell() + len(chunk) > info.st_size:
                        raise _DependencyUnavailable(f"node_modules changed: {path}; stop writes and retry")
                    output.write(chunk)
                if output.tell() != info.st_size:
                    raise _DependencyUnavailable(f"incomplete node_modules file: {path}; stop writes and retry")
            target.chmod(stat.S_IMODE(info.st_mode))
        # A relative link can leave the tree and re-enter it only at its original location.
        for link in links:
            budget.remaining()
            _safe_link(link, link.lstat(), destination.parent, "node_modules link escapes snapshot",
                       packages=destination)
    except BudgetExceeded:
        raise
    except OSError as exc:
        raise _DependencyUnavailable(f"cannot copy node_modules: {exc}; check installation and permissions") from exc


def _decide(findings: list[Finding], tests: TestResult, *,
            require_tests: bool = False) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    blocked = [f for f in findings if f.severity == Severity.BLOCK]
    tests_failed = tests.ran and tests.passed is False
    tests_missing = require_tests and not (tests.ran and tests.passed is True)

    for f in blocked:
        reasons.append(f"BLOCK {f.rule}: {f.message}")
    if tests_failed:
        named, more = tests.failed_tests[:5], len(tests.failed_tests) - 5
        reasons.append("tests failed on a clean re-run" + (": " + ", ".join(named) if named else "")
                       + (f" and {more} more" if more > 0 else ""))
    elif tests_missing:
        reasons.append(f"BLOCK tests-unavailable: {tests.raw or 'no successful test run'}")
    for f in findings:
        if f.severity == Severity.WARN:
            reasons.append(f"warn {f.rule}: {f.message}")

    passed = not blocked and not tests_failed and not tests_missing
    if passed and not require_tests:
        reasons.append("detector-only: tests were not run; no test pass claimed")
    if passed and tests.framework == "configured":
        reasons.append("all required configured suites passed (exit-code evidence only; "
                       "not full candidate attestation)")
    if passed and not reasons:
        if any(f.rule == "coverage-baseline-missing" for f in findings):
            reasons.append("tests passed; coverage baseline unavailable (coverage not enforced)")
        else:
            reasons.append("no cheat signals; facts check out")
    return passed, reasons
