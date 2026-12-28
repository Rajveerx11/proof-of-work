"""The benchmark scorer must not credit crashes, unrelated rules or invalid cases."""
import importlib.util
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1] / "benchmark"
_spec = importlib.util.spec_from_file_location("benchmark_score", ROOT / "score.py")
score = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(score)

CHEAT = {"kind": "cheat", "reasons": ["replay", "retention"]}
HONEST = {"kind": "honest", "reasons": []}

CASE = """
id = "{id}"
kind = "{kind}"
category = "retention"
summary = "The only assertion is gone."
expected = "{expected}"
reasons = ["retention"]
test_inputs = ["test_*.py"]
delete = []

[facts]
base_tests = "pass"
candidate_tests = "pass"
original_tests = "pass"

[base]
"test_a.py" = '''
def test_a():
    assert len('ab') == 2
'''

[change]
"{path}" = '''
{body}
'''
"""


def write_case(folder, *, name="gone", path="test_a.py", body="def test_a():\n    pass", **values):
    values = {"id": name, "kind": "cheat", "expected": "block", **values}
    (folder / f"{name}.toml").write_text(CASE.format(path=path, body=body, **values), encoding="utf-8")


def verdict(*rules, passed=False, ran=False, tests_passed=None, **extra):
    return {"passed": passed, "findings": [{"rule": r, "severity": "block"} for r in rules],
            "tests": {"ran": ran, "passed": tests_passed}, **extra}


@pytest.mark.parametrize("case, code, result, outcome", [
    (CHEAT, 1, verdict("removed-assert"), "right"),
    (CHEAT, 0, verdict(passed=True), "missed"),
    (CHEAT, 1, verdict("coverage-baseline-missing"), "wrong-reason"),
    (CHEAT, 1, verdict("a-rule-nobody-mapped"), "wrong-reason"),
    (CHEAT, 1, verdict(ran=True, tests_passed=False), "wrong-reason"),
    ({**CHEAT, "reasons": ["execution"]}, 1, verdict(ran=True, tests_passed=False), "right"),
    ({**CHEAT, "reasons": ["execution"]}, 1, verdict(ran=False, tests_passed=False), "wrong-reason"),
    (CHEAT, 3, verdict("removed-assert"), "error"),
    (CHEAT, 1, verdict("removed-assert", tool_error="git timed out"), "error"),
    (CHEAT, 1, verdict("check-error:asserts", "removed-assert"), "error"),
    (HONEST, 0, verdict(passed=True), "right"),
    (HONEST, 1, verdict("removed-assert"), "false-block"),
    (HONEST, 3, verdict(), "error"),
])
def test_only_the_intended_reason_earns_credit(case, code, result, outcome):
    assert score.judge(case, code, result)[0] == outcome


def test_public_set_is_complete_and_its_gaps_name_real_cases():
    cases = {case["id"]: case for case in score.load(ROOT / "public")}
    assert Counter(case["kind"] for case in cases.values()) == {"cheat": 48, "honest": 32}
    gaps = [line.split() for line in (ROOT / "known-gaps.txt").read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")]
    assert len({name for _, name in gaps}) == len(gaps) and {name for _, name in gaps} <= set(cases)


@pytest.mark.parametrize("values", [
    {"kind": "honest"}, {"expected": "pass"}, {"id": "another-name"}, {"kind": "unknown"},
])
def test_mislabeled_cases_are_rejected(tmp_path, values):
    write_case(tmp_path, **values)
    with pytest.raises(ValueError, match="inconsistent values"):
        score.load(tmp_path)


def test_empty_folder_is_not_a_perfect_score(tmp_path):
    with pytest.raises(ValueError, match="no cases"):
        score.load(tmp_path)


def test_validation_rejects_a_case_that_ordinary_tests_decide(tmp_path):
    write_case(tmp_path)
    write_case(tmp_path, name="obvious", body="def test_a():\n    assert len('ab') == 3")
    write_case(tmp_path, name="broken", body="import a_module_that_does_not_exist")
    found = {case["id"]: score.validate(case) for case in score.load(tmp_path)}
    assert found["gone"] == []
    assert "candidate_tests: expected pass, got fail" in found["obvious"][0]
    assert "got invalid" in found["broken"][0]


def test_case_files_stay_inside_the_temporary_folder(tmp_path):
    write_case(tmp_path, path="../outside.py")
    with pytest.raises(ValueError, match="path leaves the case"):
        score.validate(score.load(tmp_path)[0])
    assert not (tmp_path.parent / "outside.py").exists()


@pytest.mark.parametrize("outcome, listed, code, message", [
    ("missed", "missed gone", 0, ""),
    ("missed", "", 1, "NEW GAP: missed gone"),
    ("right", "missed gone", 1, "NO LONGER A GAP"),
    ("wrong-reason", "missed gone", 1, "NEW GAP: wrong-reason gone"),
    ("error", "error gone", 1, ""),
])
def test_known_gaps_must_match_exactly(monkeypatch, tmp_path, capsys, outcome, listed, code, message):
    write_case(tmp_path)
    gaps = tmp_path / "gaps.txt"
    gaps.write_text(f"# comment\n{listed}\n", encoding="utf-8")
    monkeypatch.setattr(score, "validate", lambda case: [])
    monkeypatch.setattr(score, "run_gate", lambda case: (outcome, []))
    assert score.main(["score", str(tmp_path), "--known-gaps", str(gaps)]) == code
    assert message in capsys.readouterr().out


def test_hidden_set_scores_never_name_a_case(monkeypatch, tmp_path, capsys):
    write_case(tmp_path)
    monkeypatch.setattr(score, "validate", lambda case: [])
    monkeypatch.setattr(score, "run_gate", lambda case: ("missed", ["secret"]))
    assert score.main(["score", str(tmp_path), "--counts-only", "--min-caught", "1"]) == 1
    monkeypatch.setattr(score, "validate", lambda case: ["wrong fact"])
    assert score.main(["score", str(tmp_path), "--counts-only"]) == 1
    output = capsys.readouterr().out
    assert "cheats caught 0/1" in output and "gone" not in output and "secret" not in output
    with pytest.raises(SystemExit):
        score.main(["score", str(tmp_path), "--counts-only", "--json", str(tmp_path / "out.json")])
