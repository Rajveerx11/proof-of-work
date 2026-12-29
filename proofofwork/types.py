"""Shared data contract. Every module speaks these types; the verdict trusts only facts."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Severity(str, Enum):
    BLOCK = "block"   # a cheat signal — fails the verdict on its own
    WARN = "warn"     # suspicious — surfaced, but does not fail alone
    INFO = "info"


@dataclass
class Finding:
    rule: str                 # stable id, e.g. "deleted-test", "fake-pass:sys-exit"
    severity: Severity
    message: str
    file: str = ""
    line: int = 0
    evidence: str = ""

    def as_dict(self) -> dict:
        return {
            "rule": self.rule, "severity": self.severity.value,
            "message": self.message, "file": self.file,
            "line": self.line, "evidence": self.evidence,
        }


# --- parsed git diff (produced by core.gitdiff, consumed by detector checks) ---
@dataclass
class DiffFile:
    path: str
    status: str                        # A added | M modified | D deleted | R renamed | C copied
    old_path: str = ""                 # populated for renames/copies
    added: list[str] = field(default_factory=list)     # added source lines (text, no +)
    removed: list[str] = field(default_factory=list)    # removed source lines (text, no -)
    is_test: bool = False
    language: str = ""                 # "python" | "js" | "ts" | ""
    candidate_lines: list[str] | None = None  # full Git candidate; None for stored fragments
    added_line_numbers: list[int] = field(default_factory=list)  # 1-based Git LF rows


@dataclass
class Diff:
    files: list[DiffFile] = field(default_factory=list)
    base_ref: str = "HEAD"
    base_commit: str = ""               # immutable policy commit (--base)
    comparison_commit: str = ""         # unique merge base used for detector input
    candidate_commit: str = ""          # HEAD before any local edits are included
    diverged_paths: list[str] = field(default_factory=list)

    def languages(self) -> set[str]:
        return {f.language for f in self.files if f.language}

    def text(self) -> str:
        """Flat unified-ish text — for the advisory judge only, never for the verdict."""
        out = []
        for f in self.files:
            out.append(f"# {f.status} {f.path}")
            out += [f"-{ln}" for ln in f.removed]
            out += [f"+{ln}" for ln in f.added]
        return "\n".join(out)


# --- facts from executing the real suite (produced by core.runner) ---
@dataclass
class TestResult:
    __test__ = False  # not a pytest test class despite the Test* name
    ran: bool = False
    passed: bool | None = None         # None = could not determine
    coverage: float | None = None      # percent 0..100 (Python for mixed suites)
    js_coverage: float | None = None   # separate JS/TS percentage in mixed suites
    framework: str = ""                # pytest | vitest | jest
    raw: str = ""                      # captured tail, for debugging
    failed_tests: list[str] = field(default_factory=list)  # pytest node IDs, at most 100
    suite_base: str = ""               # immutable reviewed config commit (configured mode)
    evidence: str = ""                 # exit-code only; not whole-candidate attestation
    required_suites: list[str] = field(default_factory=list)
    executed_suites: list[str] = field(default_factory=list)
    suites: list[dict] = field(default_factory=list)  # id, outcome, exit_code, raw


@dataclass
class MutationResult:
    ran: bool = False
    survived: int | None = None
    killed: int | None = None
    tool: str = ""                     # mutmut | stryker


@dataclass
class Verdict:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    tests: TestResult = field(default_factory=TestResult)
    mutation: MutationResult = field(default_factory=MutationResult)
    coverage_baseline: float | None = None
    judge: dict | None = None          # advisory metadata ONLY — never decides `passed`
    entry_hash: str = ""               # tamper-evident log row hash
    coverage_policy: str = "required"
    integrity_policy: str = "strict"   # effective trusted-caller enforcement mode
    execution_mode: str = "detector-only"
    coverage_status: str = "not-run"   # verified | not-verified | not-run

    coverage_baseline_source: str = ""  # measured:<immutable commit> or trusted baseline source
    coverage_baseline_measurements: dict[str, float] = field(default_factory=dict)
    base_commit: str = ""              # resolved policy base; empty if collection failed
    tool_error: str = ""               # incomplete gate evidence; CLI exit 3
    comparison_commit: str = ""
    candidate_commit: str = ""
    # status, commit, changed_inputs, regressions and runs; see docs/agent-integration.md
    replay: dict = field(default_factory=lambda: {"status": "not-run"})
    python_environments: dict[str, dict] = field(default_factory=dict)

    def as_dict(self) -> dict:
        from . import __version__

        return {
            "schema_version": 1,
            "tool_version": __version__,
            "base_commit": self.base_commit,
            "policy_commit": self.base_commit,
            "comparison_commit": self.comparison_commit,
            "candidate_commit": self.candidate_commit,
            "replay": self.replay,
            "tool_error": self.tool_error,
            "passed": self.passed,
            "reasons": self.reasons,
            "findings": [f.as_dict() for f in self.findings],
            "tests": self.tests.__dict__,
            "mutation": self.mutation.__dict__,
            "coverage_baseline": self.coverage_baseline,
            "coverage_baseline_source": self.coverage_baseline_source,
            "coverage_baseline_measurements": self.coverage_baseline_measurements,
            "python_environments": self.python_environments,
            "judge": self.judge,
            "entry_hash": self.entry_hash,
            "coverage_policy": self.coverage_policy,
            "integrity_policy": self.integrity_policy,
            "execution_mode": self.execution_mode,
            "coverage_status": self.coverage_status,
        }
