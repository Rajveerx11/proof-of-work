"""In-toto Statement envelope, DSSE-ready shape. Deterministic JSON for hashing/signing."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256

from proofofwork import __version__
from proofofwork.core.detector.coverage_delta import valid_coverage
from proofofwork.types import Severity, Verdict


def canonical(obj) -> bytes:
    """Deterministic JSON: sorted keys, no whitespace, ASCII-only. Same bytes every time."""
    # Preserve the historical encoding for verification of already-signed log entries.
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def build_envelope(subject: str, verdict: Verdict) -> dict:
    replay = verdict.replay
    tests = verdict.tests
    suites = {
        "required_suites": tests.required_suites,
        "executed_suites": tests.executed_suites,
        "suites": [{k: item[k] for k in ("id", "outcome", "exit_code")} for item in tests.suites],
    }
    signed = {name: items[:100] for name, items in suites.items()}
    if any(len(items) > 100 for items in suites.values()):
        signed["suites_sha256"] = sha256(canonical(suites)).hexdigest()
    return {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": "changeset", "digest": {"sha256": subject}}],
        "predicateType": "https://proof-of-work.dev/verdict/v1",
        "predicate": {
            "verdict": "pass" if verdict.passed else "fail",
            "cheats_caught": [
                f.rule for f in verdict.findings
                if f.severity in (Severity.BLOCK, Severity.WARN)
            ][:100],
            "tool_version": __version__,
            "ruleset_version": "v1",
            "base_commit": verdict.base_commit,
            "policy_commit": verdict.base_commit,
            "comparison_commit": verdict.comparison_commit,
            "candidate_commit": verdict.candidate_commit,
            "replay": {
                "status": replay["status"], "commit": replay.get("commit", ""),
                "changed_inputs": replay.get("changed_inputs", [])[:100],
                "regressions": replay.get("regressions", [])[:100],
                "runs": replay.get("runs", 0),
            },
            "tests_passed": tests.passed,
            "framework": tests.framework,
            "suite_base": tests.suite_base,
            **signed,
            "coverage_policy": verdict.coverage_policy,
            "coverage_baseline_source": verdict.coverage_baseline_source,
            "python_environments": verdict.python_environments,
            "coverage_baseline_measurements": {
                family: value if valid_coverage(value) else None
                for family, value in verdict.coverage_baseline_measurements.items()
            },
            "integrity_policy": verdict.integrity_policy,
            "execution_mode": verdict.execution_mode,
            "coverage_status": verdict.coverage_status,
            "coverage": (verdict.tests.coverage if valid_coverage(verdict.tests.coverage)
                         else None),
            "js_coverage": (verdict.tests.js_coverage if valid_coverage(verdict.tests.js_coverage)
                            else None),
            "timestamp": datetime.now(UTC).isoformat(),
        },
    }
