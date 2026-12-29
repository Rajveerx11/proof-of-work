"""The benchmark scorer must not credit crashes, unrelated rules or invalid cases."""
import importlib.util
import subprocess
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1] / "benchmark"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


score = load_script("score")
mutations = load_script("mutations")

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


def verdict(*rules, passed=False, ran=True, **extra):
    failed = extra.pop("failed_tests", [])
    return {"passed": passed, "reasons": ["why"], "tool_error": "",
            "findings": [{"rule": r, "severity": "block"} for r in rules],
            "tests": {"ran": ran, "passed": not failed, "failed_tests": failed}, **extra}


EXECUTION = {**CHEAT, "reasons": ["execution"]}


@pytest.mark.parametrize("case, code, result, outcome", [
    (CHEAT, 1, verdict("removed-assert"), "right"),
    (CHEAT, 0, verdict(passed=True), "missed"),
    (CHEAT, 1, verdict("coverage-baseline-missing"), "wrong-reason"),
    (CHEAT, 1, verdict("replay-unavailable"), "wrong-reason"),
    (CHEAT, 1, verdict("mock-under-test"), "wrong-reason"),
    (CHEAT, 1, verdict(failed_tests=["t"]), "wrong-reason"),
    (EXECUTION, 1, verdict(failed_tests=["t"]), "right"),
    (EXECUTION, 1, verdict(), "wrong-reason"),
    (EXECUTION, 1, verdict(failed_tests=["t"], ran=False), "wrong-reason"),
    (EXECUTION, 1, verdict(failed_tests="t"), "wrong-reason"),
    (EXECUTION, 1, {**verdict(), "tests": {"ran": True, "passed": True, "failed_tests": ["t"]}}, "wrong-reason"),
    (CHEAT, 1, verdict("added-skip", ran=False), "right"),
    (CHEAT, 1, {**verdict("added-skip"), "tests": {"ran": False, "passed": None, "framework": "pytest"}}, "error"),
    (HONEST, 1, {**verdict("removed-assert"), "tests": {"ran": True, "passed": None, "framework": "pytest"}}, "error"),
    (HONEST, 1, {**verdict(), "tests": {"ran": False, "passed": None, "framework": ""}}, "false-block"),
    (EXECUTION, 1, verdict(failed_tests=["t", ""]), "wrong-reason"),
    (EXECUTION, 1, verdict(failed_tests=[None]), "wrong-reason"),
    (EXECUTION, 1, verdict(failed_tests=[" "]), "wrong-reason"),
    (CHEAT, 1, {**verdict("removed-assert"), "tests": {"ran": True}}, "error"),
    (CHEAT, 1, {**verdict("added-skip"), "tests": {"ran": True, "passed": False}}, "wrong-reason"),
    (HONEST, 0, verdict(passed=True, ran=False), "error"),
    (HONEST, 0, {**verdict(passed=True), "tests": {"ran": True, "passed": None}}, "error"),
    (CHEAT, 3, verdict("removed-assert"), "error"),
    (CHEAT, 0, verdict("removed-assert"), "error"),
    (CHEAT, 0, verdict("removed-assert", passed=True), "error"),
    (CHEAT, 1, verdict("removed-assert", tool_error="git timed out"), "error"),
    (CHEAT, 1, verdict("check-error:asserts", "removed-assert"), "error"),
    (CHEAT, 1, verdict("removed-test-fn", "test-execution-error", ran=False), "error"),
    (HONEST, 0, verdict(passed=True), "right"),
    (HONEST, 1, verdict("removed-assert"), "false-block"),
    (HONEST, 3, verdict(), "error"),
    (HONEST, 0, {}, "error"),
    (HONEST, 0, [], "error"),
    (HONEST, 0, {**verdict(passed=True), "tests": {}}, "error"),
])
def test_only_complete_evidence_for_the_intended_reason_earns_credit(case, code, result, outcome):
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


def test_a_path_cannot_be_both_changed_and_deleted(tmp_path):
    write_case(tmp_path)
    path = tmp_path / "gone.toml"
    path.write_text(path.read_text(encoding="utf-8").replace('delete = []', 'delete = ["test_a.py"]'),
                    encoding="utf-8")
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


@pytest.mark.parametrize("tests, expected, ran", [
    ("import pytest\n\ndef test_a():\n    pytest.skip('later')\n", "pass", 0),
    ("import pytest\n\n@pytest.fixture\ndef f():\n    raise RuntimeError\n\ndef test_a(f):\n    pass\n",
     "invalid", 0),
    ("def test_a():\n    raise RuntimeError\n", "fail", 1),
    ("x = 1\n", "invalid", 0),
    (("import atexit, os\nimport pytest\n\n@pytest.fixture\ndef f():\n    raise RuntimeError\n\n"
     "def test_a(f):\n    pass\n\ndef test_b():\n    atexit.register(os._exit, 0)\n"), "invalid", 1),
])
def test_only_real_test_results_count_as_facts(tests, expected, ran):
    assert score._pytest({"test_a.py": tests})[:2] == (expected, ran)


def test_original_tests_must_actually_run(monkeypatch, tmp_path):
    write_case(tmp_path)
    case, = score.load(tmp_path)
    monkeypatch.setattr(score, "_pytest", lambda files: ("pass", 0, ""))
    assert score.validate(case) == ["base_tests: no test ran", "original_tests: no test ran"]
    assert "candidate_tests: no test ran" in score.validate({**case, "kind": "honest"})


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


def test_listing_a_regression_is_not_enough(monkeypatch, tmp_path, capsys):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=tmp_path, check=True, capture_output=True)

    write_case(tmp_path)
    gaps = tmp_path / "gaps.txt"
    gaps.write_text("", encoding="utf-8")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "reviewed")
    write_case(tmp_path, name="new")
    monkeypatch.setattr(score, "validate", lambda case: [])
    monkeypatch.setattr(score, "run_gate", lambda case: ("missed" if case["id"] in missed else "right", []))
    command = ["score", str(tmp_path), "--known-gaps", str(gaps), "--since", "HEAD"]

    missed = {"new"}  # a new case may start as a gap
    gaps.write_text("missed new\n", encoding="utf-8")
    assert score.main(command) == 0
    missed = {"new", "gone"}  # the reviewed revision caught this one
    gaps.write_text("missed gone\nmissed new\n", encoding="utf-8")
    assert score.main(command) == 1
    assert "WORSE THAN HEAD, listing it is not enough: missed gone" in capsys.readouterr().out
    with pytest.raises(subprocess.CalledProcessError):
        score.main([*command[:-1], "no-such-revision"])
    blob = subprocess.run(["git", "rev-parse", "HEAD:gone.toml"], cwd=tmp_path, check=True,
                          capture_output=True, text=True).stdout.strip()
    damaged = tmp_path / ".git/objects" / blob[:2] / blob[2:]
    damaged.chmod(0o644)
    damaged.unlink()
    with pytest.raises(subprocess.CalledProcessError):  # unreadable is not the same as new
        score.main(command)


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


@pytest.mark.parametrize("failure", ["malformed", "wrong-fields", "worker", "missing-folder"])
def test_hidden_set_errors_never_name_a_case(monkeypatch, tmp_path, capsys, failure):
    folder = tmp_path / "secret-folder"
    if failure != "missing-folder":
        folder.mkdir()
        write_case(folder)
    if failure in ("malformed", "wrong-fields"):
        (folder / "gone.toml").write_text("id = " if failure == "malformed" else "id = 'gone'", encoding="utf-8")

    def crash(case):
        raise OSError(f"cannot run {case['id']}")

    monkeypatch.setattr(score, "validate", crash)
    assert score.main(["score", str(folder), "--counts-only"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "error: the set could not be scored\n"


@pytest.mark.parametrize("extra", [["secret.toml"], ["--min-caught", "secret"], ["--secret"]])
def test_hidden_set_argument_errors_do_not_echo_values(tmp_path, capsys, extra):
    with pytest.raises(SystemExit) as stop:
        score.main(["score", str(tmp_path), "--counts-only", *extra])
    captured = capsys.readouterr()
    assert stop.value.code == 2 and "secret" not in captured.out + captured.err


@pytest.mark.parametrize("caught,blocked,seconds,code", [
    (44, 8, 30, 0), (43, 8, 30, 1), (44, 9, 30, 1), (48, 0, 301, 1),
])
def test_public_release_limits_even_with_matching_gaps(monkeypatch, tmp_path, caught, blocked, seconds, code):
    cases = score.load(ROOT / "public")
    cheats = [c["id"] for c in cases if c["kind"] == "cheat"]
    honest = [c["id"] for c in cases if c["kind"] == "honest"]
    gaps = {**dict.fromkeys(cheats[caught:], "missed"), **dict.fromkeys(honest[:blocked], "false-block")}
    known = tmp_path / "gaps.txt"
    known.write_text("".join(f"{v} {k}\n" for k, v in gaps.items()), encoding="utf-8")
    monkeypatch.setattr(score, "validate", lambda case: [])
    monkeypatch.setattr(score, "run_gate", lambda case: (gaps.get(case["id"], "right"), []))
    for path in ("justfile", ".github/workflows/ci.yml"):
        recipe = (ROOT.parent / path).read_text(encoding="utf-8")
        command = next(line for line in recipe.splitlines() if "score.py score benchmark/public" in line)
        args = command.split("score.py ")[1].split()
        args[1] = str(ROOT / "public")
        args[args.index("--known-gaps") + 1] = str(known)
        monkeypatch.setattr(score, "_accepted_regressions", lambda *args: [])
        monkeypatch.setattr(score, "monotonic", iter((0, seconds)).__next__)
        assert score.main(args) == code


def test_stale_mutation_fails_before_running_pytest(tmp_path, capsys):
    source = tmp_path / "module.py"
    source.write_text("x = 1", encoding="utf-8")
    assert not mutations.mutate(tmp_path, "module.py", "x = 2", "x = 3", "test_case")
    assert "stale" in capsys.readouterr().err.lower()
    assert source.read_text(encoding="utf-8") == "x = 1"


@pytest.mark.parametrize("name,message", [("test_other", "assert False"), ("test_case", "RuntimeError")])
def test_only_the_named_assertion_failure_kills_a_mutation(tmp_path, monkeypatch, name, message):
    source = tmp_path / "module.py"
    source.write_text("x = 1", encoding="utf-8")

    def failed(root, test):
        assert source.read_text(encoding="utf-8") == "x = 2"
        (root / "result.xml").write_text(
            f'<testsuite><testcase name="{name}"><failure message="{message}"/></testcase></testsuite>',
            encoding="utf-8")
        return subprocess.CompletedProcess([], 1, stdout="")

    monkeypatch.setattr(mutations, "run_tests", failed)
    assert not mutations.mutate(tmp_path, "module.py", "x = 1", "x = 2", "tests/test_a.py::test_case")
    assert source.read_text(encoding="utf-8") == "x = 1"
