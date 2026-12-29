"""Required coverage contracts; fixtures never trust a candidate-proposed baseline."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from proofofwork.core import js_scripts, runner
from proofofwork.core.detector.coverage_delta import (
    METRIC,
    coverage_findings,
    coverage_identity,
    read_baseline,
    read_baseline_metadata,
    write_baseline,
)
from proofofwork.core.sandbox import RunOutput
from proofofwork.core.sandbox.local import LocalSandbox
from proofofwork.types import Severity, TestResult

PY_COUNTS = {"num_statements": 10, "covered_lines": 10, "percent_covered": 100}
PY_REPORT = {"meta": {"branch_coverage": False}, "files": {"app.py": {"summary": PY_COUNTS}},
             "totals": PY_COUNTS}
JS_LINES = {"lines": {"total": 10, "covered": 10, "pct": 100}}
JS_REPORT = {"total": JS_LINES, "app.js": JS_LINES}
PYTEST_REPORT = json.dumps({"version": 1, "exitstatus": 0, "tests": {"t": "passed"}, "collection_errors": [],
                            "rewritten": [], "unfinished": [], "deselected": []})
JS_WITNESS = {"numPassedTests": 1, "numFailedTests": 0, "numFailedTestSuites": 0, "success": True}


@pytest.mark.parametrize("framework", ["pytest", "jest", "vitest", "pytest+vitest"])
def test_required_missing_coverage_blocks_without_changing_legacy_default(framework):
    result = TestResult(ran=True, passed=True, framework=framework)
    assert coverage_findings(result, 90)[0].severity == Severity.INFO
    assert coverage_findings(result, 90, require_coverage=True)[0].severity == Severity.BLOCK


def test_required_mixed_missing_and_dropped_measurements_block():
    result = TestResult(ran=True, passed=True, coverage=100, js_coverage=None,
                        framework="pytest+vitest")
    assert coverage_findings(result, 90, require_coverage=True)[0].rule == "coverage-unavailable"
    result.js_coverage = 70
    assert coverage_findings(result, 90, require_coverage=True)[0].rule == "coverage-drop"
    result.js_coverage = 90
    assert coverage_findings(result, 90, require_coverage=True) == []


@pytest.mark.parametrize("baseline,framework,rule", [
    (None, "pytest", "coverage-baseline-missing"),
    (float("nan"), "pytest", "coverage-baseline-invalid"),
    (90, "configured", "coverage-incomparable"),
])
def test_required_missing_invalid_or_unknown_identity_blocks(baseline, framework, rule):
    result = TestResult(ran=True, passed=True, coverage=100, framework=framework)
    assert coverage_findings(result, baseline, require_coverage=True)[0].rule == rule


@pytest.mark.parametrize("reader,report,key", [
    (runner._read_coverage_json, PY_REPORT, "percent_covered"),
    (runner._read_js_summary, JS_REPORT, "pct"),
])
@pytest.mark.parametrize("value", [None, "100", True, -1, 101, float("nan"), float("inf"), 80])
def test_report_percentage_must_be_finite_bounded_and_consistent(tmp_path, reader, report, key, value):
    data = json.loads(json.dumps(report))
    summary = data["totals"] if key == "percent_covered" else data["total"]["lines"]
    summary[key] = value
    path = tmp_path / "report.json"
    path.write_text(json.dumps(data))
    assert reader(str(path)) is None


@pytest.mark.parametrize("content", ["bad", "[]", "{}", '{"total":null}'])
def test_missing_malformed_and_empty_reports_rejected(tmp_path, content):
    path = tmp_path / "report.json"
    for reader in (runner._read_coverage_json, runner._read_js_summary):
        assert reader(str(path)) is None
        path.write_text(content)
        assert reader(str(path)) is None
        path.unlink()


@pytest.mark.parametrize("report_code,write_report,timed_out", [(0, False, False), (1, True, False), (0, True, True)])
def test_python_report_failure_cannot_reuse_stale_data(tmp_path, report_code, write_report, timed_out):
    (tmp_path / ".coverage").write_text("stale data")
    (tmp_path / "coverage.json").write_text(json.dumps(PY_REPORT))
    destinations = []

    class Model:
        def run(self, cmd, **kwargs):
            if "-c" in cmd:
                return RunOutput(code=0, stdout="", stderr="")
            env = kwargs["env"]
            assert env["COVERAGE_PROCESS_START"] == env["COVERAGE_PROCESS_CONFIG"] == ""
            assert Path(env["COVERAGE_FILE"]).parent != tmp_path
            assert not Path(env["COVERAGE_FILE"]).exists()
            if "-q" in cmd:
                Path(env["PROOFOFWORK_PYTEST_WITNESS"]).write_text(PYTEST_REPORT)
            if "json" in cmd:
                destinations.append(cmd[-1])
                assert not Path(cmd[-1]).exists()
                if write_report:
                    Path(cmd[-1]).write_text(json.dumps(PY_REPORT))
                return RunOutput(code=report_code, stdout="", stderr="report error", timed_out=timed_out)
            return RunOutput(code=0, stdout="", stderr="")
    result = runner._run_python(Model(), str(tmp_path))
    assert result.passed and result.coverage is None
    assert coverage_findings(result, 90, require_coverage=True)[0].severity == Severity.BLOCK
    assert (tmp_path / ".coverage").read_text() == "stale data"
    assert destinations and not Path(destinations[0]).exists()


@pytest.mark.parametrize("collect_coverage", [True, False])
def test_missing_python_coverage_tool_and_explicit_test_only_are_not_verified(tmp_path, collect_coverage):
    commands = []

    class Model:
        def run(self, cmd, **kwargs):
            commands.append(cmd)
            if "-q" in cmd:
                Path(kwargs["env"]["PROOFOFWORK_PYTEST_WITNESS"]).write_text(PYTEST_REPORT)
            return RunOutput(code=1 if "import coverage" in cmd else 0, stdout="", stderr="")
    result = runner._run_python(Model(), str(tmp_path), collect_coverage=collect_coverage)
    assert result.passed and result.coverage is None and "NOT verified" in result.raw
    if not collect_coverage:
        assert not any("import coverage" in cmd for cmd in commands)


@pytest.mark.parametrize("framework", ["jest", "vitest"])
@pytest.mark.parametrize("mode", ["stale", "failed-report", "failed-test-zero-exit", "test-only", "pass"])
def test_modelled_js_fresh_reports_status_and_explicit_opt_out(tmp_path, monkeypatch, framework, mode):
    (tmp_path / "package.json").write_text(json.dumps({"devDependencies": {framework: "1"}}))
    script = tmp_path / "node_modules" / framework / "cli.js"
    script.parent.mkdir(parents=True)
    script.touch()
    (script.parent / "package.json").write_text(json.dumps({"bin": {framework: "cli.js"}}))
    monkeypatch.setattr(runner.shutil, "which", lambda name: name)
    old = tmp_path / "coverage/coverage-summary.json"
    old.parent.mkdir()
    old.write_text(json.dumps(JS_REPORT))
    commands = []
    outputs = []

    class Model:
        def run(self, cmd, **kwargs):
            commands.append(cmd)
            assert cmd[:2] == ["node", str(script.resolve())]
            output = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("--outputFile="))
            outputs.append(output)
            assert not Path(output).exists()
            witness = {**JS_WITNESS}
            if mode == "failed-test-zero-exit":
                witness.update(numFailedTests=1, numFailedTestSuites=1, success=False)
            Path(output).write_text(json.dumps(witness))
            if "--coverage" in cmd:
                directory = next(arg.split("=", 1)[1] for arg in cmd if
                                 arg.startswith(("--coverageDirectory=", "--coverage.reportsDirectory=")))
                assert Path(directory).is_dir() and Path(directory) != old.parent
                if mode != "stale":
                    Path(directory, "coverage-summary.json").write_text(json.dumps(JS_REPORT))
            return RunOutput(code=1 if mode == "failed-report" else 0, stdout="", stderr="")
    result = runner._run_js(Model(), str(tmp_path), collect_coverage=mode != "test-only")
    assert result.passed is (mode not in {"failed-report", "failed-test-zero-exit"})
    if mode == "pass":
        assert result.coverage == 100
    if mode == "stale":
        assert result.coverage is None
        assert coverage_findings(result, 90, require_coverage=True)[0].rule == "coverage-unavailable"
    if mode == "test-only":
        disabled = "--coverage.enabled=false" if framework == "vitest" else "--coverage=false"
        assert disabled in commands[0] and "--coverage" not in commands[0]
        assert result.coverage is None and "NOT verified" in result.raw
    assert old.exists() and outputs and not Path(outputs[0]).exists()


def _install(folder, name, entry):
    package = folder / "node_modules" / name
    package.mkdir(parents=True)
    (package / "cli.js").touch()
    (package / "package.json").write_text(json.dumps({"bin": entry}))
    return (package / "cli.js").resolve()


def test_js_runner_is_the_installed_one(tmp_path):
    root = tmp_path / "repo/packages/app"
    root.mkdir(parents=True)
    _install(tmp_path, "jest", "cli.js")  # outside the repository
    (tmp_path / "repo/.git").mkdir()
    assert runner._js_entry(str(root), "jest") is None
    hoisted = _install(tmp_path / "repo", "jest", {"jest": "./cli.js"})
    assert runner._js_entry(str(root), "jest") == hoisted
    assert runner._js_entry(str(root), "vitest") is None
    _install(root, "jest", {"jest": "../../../../cli.js"})
    (tmp_path / "repo/cli.js").touch()
    assert runner._js_entry(str(root), "jest") is None  # not a file of the package


@pytest.mark.parametrize("package,expected", [
    ({"devDependencies": {"jest": "30"}}, "jest"),
    ({"devDependencies": {"jest": "30", "eslint-plugin-vitest": "1"}}, "jest"),
    ({"dependencies": {"vitest": "5"}, "scripts": {"old": "jest"}}, "vitest"),
    ({"devDependencies": {"jest": "30", "vitest": "5"}, "scripts": {"test": "vitest run"}}, "vitest"),
    ({"devDependencies": {"jest": "30", "vitest": "5"}}, "vitest+jest"),
    ({"devDependencies": {"jest": "30"}, "scripts": {"test": "jest && vitest run"}}, "vitest+jest"),
    ({"scripts": {"test": "react-scripts test"}, "dependencies": {"@testing-library/jest-dom": "6"}}, "jest"),
    ({"scripts": {"test": "NODE_ENV=test jest --ci"}}, "jest"),
    ({"scripts": {"test": "npm run lint-jest-rules", "lint-jest-rules": "eslint ."}, "devDependencies": {"eslint-plugin-vitest": "1"}}, "jest"),
    ({"devDependencies": {"eslint-plugin-vitest": "1"}}, ""),
    ({"devDependencies": {"jest": "30"}, "scripts": {"test": "npm run test:unit", "test:unit": "vitest run"}}, "vitest"),
    ({"devDependencies": {"jest": "30"}, "scripts": {"test": "run-s test:*", "test:a": "vitest run", "test:b": "jest"}},
     "vitest+jest"),
])
def test_js_framework_is_the_one_the_project_runs(tmp_path, package, expected):
    _install(tmp_path, "jest", "cli.js")
    (tmp_path / ".git").mkdir()
    assert "+".join(runner._js_frameworks(str(tmp_path), package)) == expected
    if "+" in expected:  # running only one of them would hide the other's failures
        (tmp_path / "package.json").write_text(json.dumps(package))
        result = runner.run_tests(None, str(tmp_path), {"js"})
        assert result.passed is None and result.framework == expected and "both" in result.raw


@pytest.mark.parametrize("scripts,expected", [
    ({"test": "jest"}, [()]),
    ({"build": "tsc"}, []),
    ({"test": "vitest run --config vitest.unit.config.mjs src"}, [("--config", "vitest.unit.config.mjs")]),
    ({"test": "npm run unit", "unit": "jest -c=jest.unit.js --ci"}, [("-c", "jest.unit.js")]),
    ({"test": "yarn jest", "jest": "jest --config jest.a.js"}, [("--config", "jest.a.js")]),
    ({"test": "bash -c \"jest --rootDir 'my app'\""}, [("--rootDir", "my app")]),
    ({"test": "jest a && jest b"}, [()]),
    ({"test": "npm run unit -- --config unit.mjs", "unit": "vitest run"}, [("--config", "unit.mjs")]),
    ({"test": "yarn unit -c jest.unit.cjs", "unit": "tsc && jest"}, [("-c", "jest.unit.cjs")]),
    ({"test": "npm run unit -- -c a.js && npm run unit -- -c b.js", "unit": "jest"}, [("-c", "a.js"), ("-c", "b.js")]),
    ({"test": "jest", "jest": "jest --config unit.cjs"}, [()]),
    ({"test": "node --run unit", "unit": "jest --config configs\\unit.js"}, [("--config", "configs\\unit.js")]),
    ({"test": "concurrently npm:test:*", "test:a": "jest -c a.js", "test:lint": "eslint ."}, [("-c", "a.js")]),
    ({"test": "jest --config '{\"rootDir\": \"x\"}'"}, [("--config", '{"rootDir": "x"}')]),
    ({"test": "yarn unit --config unit.mjs", "unit": "vitest run"}, [("--config", "unit.mjs")]),
    ({"test": "npm run \"test:unit\"", "test:unit": "vitest run --config unit.mjs"}, [("--config", "unit.mjs")]),
    ({"test": "run-s 'unit -- --config unit.mjs' \"lint\"", "unit": "vitest run", "lint": "eslint ."},
     [("--config", "unit.mjs")]),
    ({"test": "npm run \"unit\" -- \"--config\" \"my unit.mjs\"", "unit": "vitest"}, [("--config", "my unit.mjs")]),
    ({"test": "node node_modules/jest/bin/jest.js --config jest.config.js"}, [("--config", "jest.config.js")]),
    ({"test": "jest && jest -c e2e.js"}, [(), ("-c", "e2e.js")]),
    ({"test": "concurrently \"jest -c a.js\" \"jest -c b.js\""}, [("-c", "a.js"), ("-c", "b.js")]),
    ({"test": "concurrently npm:smoke \"vitest run --config unit.mjs\"", "smoke": "vitest run"},
     [(), ("--config", "unit.mjs")]),
    ({"test": "concurrently -n jest,lint \"npm:unit -- -c a.js\" npm:lint", "unit": "jest", "lint": "eslint ."},
     [("-c", "a.js")]),
    ({"test": "yarn concurrently yarn:unit yarn:lint", "unit": "jest -c a.js", "lint": "eslint ."}, [("-c", "a.js")]),
    ({"test": "run-p --max-parallel 2 lint unit", "unit": "jest -c a.js", "lint": "eslint ."}, [("-c", "a.js")]),
    ({"test": "start-server-and-test start http://localhost:3000 \"jest -c a.js\"", "start": "node ."}, [("-c", "a.js")]),
    ({"test": "npm-run-all -p unit lint", "unit": "jest -c a.js", "lint": "eslint ."}, [("-c", "a.js")]),
    ({"test": "run-p -l unit smoke", "unit": "jest -c a.js", "smoke": "jest"}, [(), ("-c", "a.js")]),
    ({"test": "run-s test:*", "test:unit": "jest -c a.js", "test:unit:ci": "jest"}, [("-c", "a.js")]),
    ({"test": "run-s test:**", "test:unit": "jest -c a.js", "test:unit:ci": "jest"}, [(), ("-c", "a.js")]),
    ({"test": "concurrently 'npm:test:*'", "test:unit": "jest -c a.js", "test:unit:ci": "jest"}, [(), ("-c", "a.js")]),
    # A call that leads to another package does not mean the script of the same name here.
    ({"test": "npm run test --workspace=web && npm test -w web && jest -c a.js"}, [("-c", "a.js")]),
    ({"test": "npm run build -w web && pnpm --filter web unit && jest", "build": "tsc"}, [()]),
    ({"test": "cd web && npm run build && jest && cd .. && jest -c a.js", "build": "tsc"}, [("-c", "a.js")]),
    ({"test": "concurrently \"npm run test:*\"", "test:a": "jest -c a.js"}, [("-c", "a.js")]),
    ({"test": "yarn jest -w 2 -c a.js"}, [("-c", "a.js")]),
    # Installed programs, optional scripts and builds in other packages do not decide which suite runs.
    ({"test": "npm ci && yarn tsc && yarn run eslint . && jest -c a.js", "ci": "npm test"}, [("-c", "a.js")]),
    ({"test": "npm run lint --if-present && npm run --if-present setup:db && jest -c a.js"}, [("-c", "a.js")]),
    ({"test": "pnpm run --if-present test:setup && npm run tsc '' && jest -c a.js", "tsc": "tsc"}, [("-c", "a.js")]),
    ({"test": "pnpm -r build && npm run build -w packages/a && (cd web && npm run build) && jest"}, [()]),
    ({"test": "echo \"see npm run gone\" && jest"}, [()]),
    ({"test": "npm exec jest -- -c a.js"}, [("-c", "a.js")]),
])
def test_js_options_that_choose_the_suite_are_kept(tmp_path, monkeypatch, scripts, expected):
    framework = "vitest" if "vitest" in str(scripts) else "jest"
    assert js_scripts.started(scripts).get(framework, []) == expected
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts, "devDependencies": {framework: "1"}}))
    _install(tmp_path, framework, "cli.js")
    monkeypatch.setattr(runner.shutil, "which", lambda name: name)
    commands = []

    class Recorder:
        def run(self, cmd, **options):
            commands.append(cmd)
            return RunOutput(1, "", "")

    result = runner.run_tests(Recorder(), str(tmp_path), {"js"})
    if len(expected) > 1:
        assert not commands and result.passed is None and "different settings" in result.raw
    else:
        assert all(option in commands[0] for option in (expected or [()])[0])


@pytest.mark.parametrize("script", [
    "pnpm -r test:unit", "yarn workspaces foreach test", "npm run gone", "npm --prefix api test", "bun test",
    # The missing script fails the whole command, whatever the others do.
    "npm run smoke && npm run test:api", "run-s smoke test:api", "npm run jest", "npm run smoke && yarn test:api",
    "concurrently npm:smoke npm:gone", "node --run gone && jest", "pnpm run gone && jest", "run-p smoke gone:*",
    "start-server-and-test smoke 3000 test:api", "npm-run-all -s test:api smoke", "npm run smo*", "run-s gone:* smoke",
    # Another package's suite is not evidence for this one.
    "npm run smoke -w web", "cd web && sh -c 'jest'", "pnpm -r run unit -- --verbose",
    # Not certain, although another command starts a runner.
    "npm run unit --workspaces=false && jest -c a.js", "pnpm -r unit && jest", "npm --prefix . run unit && jest",
    "jest && cd web && node -v && cd - && npm run unit", "jest && pushd web", "jest && cd $WEB && npm run unit",
    "run-s 'smo**e' 'test:**:ci'", "run-s 'test:!(ci)' smoke", "run-s 'smoke -- {@}' -- -c a.js",
    "concurrently -P 'jest {@}' -- -c a.js", "npm run smoke --config=a.js", "pnpm run smoke -- --config a.js", "jest -- -c a.js", "npm exec -- jest -- -c a.js",
    "pnpm run test:setup --if-present && jest",
"cd web && jest", "(cd web && npm run smoke)", "yarn workspace web jest",
    # These never end.
    "npm test", "npm run loop", "npm run smoke && npm run loop", "npm run grow",
])
def test_a_test_script_that_leads_elsewhere_is_missing_evidence(tmp_path, script):
    scripts = {"test": script, "smoke": "jest", "loop": "npm run back", "back": "npm run loop", "grow": "npm run grow -- x",
               "unit": "jest -c b.js"}
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts, "devDependencies": {"jest": "1"}}))
    _install(tmp_path, "jest", "cli.js")
    result = runner.run_tests(None, str(tmp_path), {"js"})
    assert result.passed is None and result.framework and "cannot tell which suite" in result.raw


@pytest.mark.parametrize("missing", ["package", "node"])
def test_missing_js_tools_are_missing_evidence(tmp_path, monkeypatch, missing):
    (tmp_path / "package.json").write_text(json.dumps({"devDependencies": {"jest": "30"}}))
    if missing == "node":
        _install(tmp_path, "jest", "cli.js")
    monkeypatch.setattr(runner.shutil, "which", lambda name: None if missing == "node" else name)
    result = runner.run_tests(None, str(tmp_path), {"js"})
    assert result.framework == "jest" and result.passed is None and not result.ran
    assert ("Node.js" if missing == "node" else "npm ci") in result.raw


@pytest.mark.parametrize("updates", [
    {"numPassedTests": 0, "numPendingTests": 10},
    {"numFailedTestSuites": 1},
    {"success": False},
    {"numPassedTests": True},
    {"numFailedTests": -1},
    {"numFailedTestSuites": "0"},
])
def test_js_report_cannot_infer_success_from_zero_exit_or_skipped_totals(tmp_path, updates):
    report = tmp_path / "tests.json"
    report.write_text(json.dumps({**JS_WITNESS, **updates}))
    assert runner._executed_js(str(report))[1] is False


@pytest.mark.parametrize("framework,threshold", [("pytest", float("nan")), ("jest", -1)])
def test_invalid_required_policy_threshold_blocks(framework, threshold):
    result = TestResult(ran=True, passed=True, coverage=100, framework=framework)
    assert coverage_findings(result, 90, require_coverage=True, threshold=threshold)[0].rule == "coverage-policy-invalid"


def test_baseline_identity_is_opt_in_and_legacy_read_write_compatible(tmp_path):
    legacy = tmp_path / "legacy"
    strict = tmp_path / "strict"
    write_baseline(str(legacy), 90)
    assert read_baseline_metadata(str(legacy)) == {"coverage": 90}
    write_baseline(str(strict), 90, identity=["js", "python"])
    assert read_baseline(str(strict)) == 90
    assert read_baseline_metadata(str(strict)) == {
        "coverage": 90, "metric": METRIC, "languages": ["js", "python"]}
    assert coverage_identity(TestResult(framework="pytest+jest")) == ["js", "python"]
    with pytest.raises(FileExistsError):
        write_baseline(str(strict), 0, identity=["python"])


def test_actual_baseline_comparison_positive_and_negative(tmp_path):
    """Reviewed fixture floor is fixed at 100, never taken from candidate baseline bytes."""
    (tmp_path / "app.py").write_text("def value():\n    return 1\n")
    (tmp_path / "test_app.py").write_text(
        "from app import value\n\ndef test_value():\n    assert value() == 1\n")
    # Candidate config cannot switch metrics or omit uncovered app lines.
    (tmp_path / ".coveragerc").write_text("[run]\nbranch = True\nomit = app.py\n")
    positive = runner.run_tests(LocalSandbox(), str(tmp_path), {"python"})
    assert positive.ran and positive.passed and positive.coverage == 100, positive.raw
    assert coverage_findings(positive, 100, require_coverage=True) == []
    (tmp_path / "app.py").write_text("def value():\n    return 1\n\ndef uncovered():\n" +
                                   "".join(f"    v{i} = {i}\n" for i in range(40)))
    negative = runner.run_tests(LocalSandbox(), str(tmp_path), {"python"})
    assert negative.ran and negative.passed, negative.raw
    assert coverage_findings(negative, 100, require_coverage=True)[0].rule == "coverage-drop"


def test_reports_made_up_during_collection_are_not_execution(tmp_path):
    (tmp_path / "test_app.py").write_text("def test_value():\n    raise RuntimeError\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --collect-only\n")
    (tmp_path / "conftest.py").write_text(
        "from _pytest.reports import TestReport\n\ndef pytest_collection_finish(session):\n"
        "    item = session.items[0]\n    for when in ('setup', 'call', 'teardown'):\n"
        "        session.config.hook.pytest_runtest_logreport(report=TestReport(\n"
        "            item.nodeid, item.location, {}, 'passed', None, when))\n")
    result = runner._run_python(LocalSandbox(), str(tmp_path), collect_coverage=False)
    assert not result.ran and result.passed is False, result.raw


def test_a_pytest_crash_is_reported_apart_from_a_run_without_tests(tmp_path):
    (tmp_path / "test_app.py").write_text("import pytest\n\ndef test_value():\n    pytest.skip('later')\n")
    skipped = runner._run_python(LocalSandbox(), str(tmp_path), collect_coverage=False)
    assert not skipped.ran and skipped.passed is False
    (tmp_path / "conftest.py").write_text("def pytest_sessionstart():\n    raise RuntimeError\n")
    crashed = runner._run_python(LocalSandbox(), str(tmp_path), collect_coverage=False)
    assert not crashed.ran and crashed.passed is None, crashed.raw
    assert "pytest did not finish (exit code 3)" in crashed.raw
    (tmp_path / "conftest.py").write_text("def pytest_runtest_setup():\n    raise RuntimeError\n")
    broken = runner._run_python(LocalSandbox(), str(tmp_path), collect_coverage=False)
    assert broken.passed is False and broken.failed_tests == ["test_app.py::test_value"], broken.raw


@pytest.mark.parametrize("collect_coverage", [True, False])
def test_actual_python_collection_only_cannot_claim_execution(tmp_path, collect_coverage):
    (tmp_path / "test_app.py").write_text("def test_value():\n    assert 1 == 1\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --collect-only\n")
    result = runner._run_python(LocalSandbox(), str(tmp_path), collect_coverage=collect_coverage)
    assert not result.ran and result.passed is False, result.raw


@pytest.mark.parametrize("framework,report", [
    ("pytest", {**PY_REPORT, "files": {"app.py": {}}}),
    ("pytest", {**PY_REPORT, "files": {"app.py": {"summary": {
        "num_statements": 9, "covered_lines": 9, "percent_covered": 100}}}}),
    ("jest", {"total": JS_REPORT["total"]}),
    ("vitest", {**JS_REPORT, "app.js": {"lines": {"total": 10, "covered": 11, "pct": 100}}}),
])
def test_impossible_file_evidence_exits_three(tmp_path, monkeypatch, capsys, framework, report):
    from proofofwork.interfaces.cli import main
    from tests.test_production_policies import payload, repo

    python = framework == "pytest"
    base = repo(tmp_path, payload(90, ["python" if python else "js"]))
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report))
    read = runner._read_coverage_json if python else runner._read_js_summary
    monkeypatch.setattr(runner, "run_tests", lambda *a, **kw: TestResult(
        ran=True, passed=True, framework=framework, coverage=read(str(path))))
    code = main(["check", "--root", str(tmp_path), "--base", base, "--json"])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 3 and not verdict["passed"]
    assert "coverage report" in verdict["tool_error"]


@pytest.mark.parametrize("fields", [
    '"covered":11, "covered":10, "pct":100',
    '"covered":10, "pct":100, "skipped":NaN',
    '"covered":10, "pct":99.99',
])
def test_ambiguous_or_impossible_js_summary_cannot_supply_coverage(tmp_path, fields):
    path = tmp_path / "summary.json"
    path.write_text('{"total":{"lines":{"total":10,' + fields + '}},"app.js":' + json.dumps(JS_LINES) + '}')
    assert runner._read_js_summary(str(path)) is None


def test_truncated_js_percentage_and_empty_source_file_are_valid(tmp_path):
    path = tmp_path / "summary.json"
    counts = {"lines": {"total": 3, "covered": 2, "pct": 66.66}}
    path.write_text(json.dumps({"total": counts, "app.js": counts,
                                "empty.js": {"lines": {"total": 0, "covered": 0, "pct": 100}}}))
    assert runner._read_js_summary(str(path)) == 66.66
