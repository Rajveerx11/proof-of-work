"""Re-run the real suite through the sandbox and read the TRUE result.

Never the agent's word: pass/fail needs both the process exit code and a record of every test,
coverage comes from the tool's own JSON. Always routes through `sandbox.run(...)` so isolation stays swappable.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sys
import tempfile
from contextvars import ContextVar
from pathlib import Path

from ..types import TestResult
from . import js_scripts
from .sandbox import RequiredCommands, RunOutput, Sandbox, SandboxError

_TAIL = 2000  # chars of output kept for debugging
# Read by pytest_reporter.py, which is never imported here because pytest is optional.
_REPORT_PATH = "PROOFOFWORK_PYTEST_WITNESS"


# The project's own interpreter for every built-in Python run of one check. None means the gate's.
test_python: ContextVar[str | None] = ContextVar("test_python", default=None)


def _tail(out: RunOutput) -> str:
    return (out.stdout + out.stderr)[-_TAIL:]


def run_tests(sandbox: Sandbox, root: str, languages: set[str], *,
              python_env: dict[str, str] | None = None,
              collect_coverage: bool = True) -> TestResult:
    python = "python" in languages
    javascript = bool(languages.intersection({"js", "ts"}))
    coverage_args = {} if collect_coverage else {"collect_coverage": False}
    if python and javascript:
        py = _run_python(sandbox, root, env=python_env, **coverage_args)
        js = _run_js(sandbox, root, **coverage_args)
        if py is None or js is None:
            missing = "Python" if py is None else "JS/TS"
            return TestResult(ran=False, framework="+".join(
                r.framework for r in (py, js) if r is not None),
                raw=f"required {missing} test suite unavailable; both language suites required")
        results = (py.passed, js.passed)
        passed = False if False in results else None if None in results else True
        return TestResult(ran=py.ran and js.ran, passed=passed,
                          coverage=py.coverage, js_coverage=js.coverage,
                          framework=f"{py.framework}+{js.framework}", failed_tests=py.failed_tests,
                          raw=f"Python: {py.raw}\nJS/TS: {js.raw}")
    if python:
        return _run_python(sandbox, root, env=python_env, **coverage_args) or TestResult(ran=False, raw=(
            "pytest is missing from the Python that runs the tests; install the project's test dependencies there, "
            "or pass --test-python, then rerun"))
    if javascript:
        return _run_js(sandbox, root, **coverage_args) or TestResult(ran=False, raw=(
            "package.json names neither Jest nor Vitest; add one, or configure a test suite"))
    return TestResult(ran=False)


# --- Python: pytest, coverage via coverage.py if present ---
def project_python() -> tuple[str, dict[str, str]]:
    """The interpreter for the project's tests, and the environment that activates it."""
    python = test_python.get()
    if not python:
        return sys.executable, {}
    scripts = os.path.dirname(python)
    env = {"PATH": os.pathsep.join((scripts, os.environ.get("PATH", "")))}
    if os.path.isfile(os.path.join(os.path.dirname(scripts), "pyvenv.cfg")):
        env["VIRTUAL_ENV"] = os.path.dirname(scripts)
    return python, env


def python_environment(*, base: bool) -> dict:
    """Identify installed packages with the test interpreter, outside either source tree."""
    python, env = project_python()
    if base:
        # The frozen checkout replaces inherited import paths and disables user packages.
        env.update(PYTHONPATH="", PYTHONNOUSERSITE="1")
    probe = """
import json, platform
from importlib.metadata import distributions
# A broken installation can leave a package without a name or version.
packages = sorted((str(d.metadata['Name']), str(d.version)) for d in distributions())
print(json.dumps({'version': platform.python_version(), 'distributions': packages}))
"""
    with tempfile.TemporaryDirectory() as directory:
        output = RequiredCommands().run([python, "-c", probe], cwd=directory, env=env, timeout=30)
    try:
        data = json.loads(output.stdout)
        packages = data["distributions"]
        if (output.code == 0 and isinstance(data["version"], str) and data["version"]
                and isinstance(packages, list) and packages
                and all(isinstance(pair, list) and len(pair) == 2
                        and all(isinstance(s, str) and s for s in pair) for pair in packages)):
            return data
    except (ValueError, TypeError, KeyError):
        pass
    raise SandboxError("cannot identify Python environment; provision pytest and coverage "
                       "in a dedicated environment and pass --test-python")


def _has_module(sandbox: Sandbox, root: str, mod: str, env: dict[str, str] | None = None) -> bool:
    out = sandbox.run([project_python()[0], "-c", f"import {mod}"], cwd=root, env=env, timeout=30)
    return out.code == 0


def _pytest_reporter(directory: str, env: dict[str, str]) -> tuple[str, str, dict[str, str]]:
    # A unique name and location: the checked project may contain its own `proofofwork` package.
    module = os.path.basename(directory).replace("-", "_") + "_reporter"
    path = os.path.join(directory, "executed.json")
    shutil.copyfile(os.path.join(os.path.dirname(__file__), "pytest_reporter.py"),
                    os.path.join(directory, module + ".py"))
    pythonpath = env.get("PYTHONPATH", os.environ.get("PYTHONPATH", ""))
    return module, path, {**env, "PYTHONPATH": os.pathsep.join((directory, pythonpath)),
                         _REPORT_PATH: path}


def _load_record(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
        lists = [record[key] for key in ("collection_errors", "rewritten", "unfinished", "deselected")]
        if (record["version"] == 1 and type(record["exitstatus"]) is int and isinstance(record["tests"], dict)
                and all(isinstance(value, list) for value in lists)
                and set(record["tests"].values()) <= {"passed", "failed", "skipped", "xfailed", "not-run"}):
            return record
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def repository_tests(record: dict, project: str, prefix: str) -> dict[str, str]:
    """The outcome of each test by its path in the repository.

    pytest names tests from the directory of its settings, which can be above or below the checked one.
    `prefix` is the checked directory `project` below the repository top.
    """
    top = os.path.realpath(os.path.join(project, os.path.relpath(".", prefix or ".")))
    start = os.path.relpath(os.path.realpath(record.get("rootdir", project)), top)
    tests = {}
    for test, outcome in record["tests"].items():
        path, separator, name = test.partition("::")
        tests[Path(os.path.normpath(os.path.join(start, path))).as_posix() + separator + name] = outcome
    return tests


def _answer(run: RunOutput, record: dict | None) -> tuple[bool, int]:
    """Whether pytest came to an answer, good or bad, instead of being stopped, and its exit code.

    0: all passed or skipped, 1: some failed, 5: none collected. Tests that cannot be collected make
    pytest stop with another code, which is an answer too. Code 1 or 5 is none when tests are missing
    and nothing failed.
    """
    if record is None:
        return False, run.code
    # A project hook can change the exit code, so use the recorded one when it says more.
    code = record["exitstatus"] if run.code in (0, 1, 5) else run.code
    stopped = code != 0 and record["unfinished"] and not record["rewritten"] and "failed" not in record["tests"].values()
    return not run.timed_out and (bool(record["collection_errors"]) or (code in (0, 1, 5) and not stopped)), code


def run_original_tests(sandbox: Sandbox, root: str, config: str,
                       env: dict[str, str] | None = None) -> tuple[dict | None, str]:
    """Run pytest with a chosen settings file. Return what each test did, or None, and the output."""
    root = os.path.abspath(root)
    python, activated = project_python()
    env = {**activated, **(env or {}), "COVERAGE_PROCESS_START": "", "COVERAGE_PROCESS_CONFIG": ""}
    with tempfile.TemporaryDirectory(prefix="proofofwork-replay-run-") as directory:
        module, path, run_env = _pytest_reporter(directory, env)
        # Run everything, so that one failure cannot hide the state of the other tests.
        # pytest starts from the directory of its settings, which can be above the checked one.
        settings = os.path.normpath(os.path.join(root, config))
        run = sandbox.run([python, "-m", "pytest", "-q", "-p", module, "-c", settings,
                           "--rootdir", os.path.dirname(settings), "--maxfail=0", "--continue-on-collection-errors"],
                          cwd=root, env=run_env)
        record = _load_record(path)
        return (record if _answer(run, record)[0] else None), _tail(run)


def _read_pytest_report(record: dict | None) -> tuple[bool, str, list[str]]:
    """Return whether any test ran, why the record does not support a pass ("" if it does), and failed tests."""
    if record is None:
        return False, "pytest execution unavailable (missing or invalid test record)", []
    tests = record["tests"]
    lists = [record[key] for key in ("collection_errors", "rewritten", "unfinished")]
    executed = any(outcome in ("passed", "failed") for outcome in tests.values())
    failed = sorted(test for test, outcome in tests.items() if outcome == "failed")
    for problem, names in (("could not be collected", lists[0]), ("failed but were reported otherwise", lists[1]),
                           ("failed", failed), ("were collected but did not finish", lists[2])):
        if names:
            return executed, f"{len(names)} test(s) {problem}: {', '.join(map(str, names[:5]))}", failed
    return executed, "" if executed else "pytest execution unavailable (no test ran)", failed


def _run_python(sandbox: Sandbox, root: str, *, env: dict[str, str] | None = None,
                collect_coverage: bool = True) -> TestResult | None:
    root = os.path.abspath(root)
    python, activated = project_python()
    env = {**activated, **(env or {}), "COVERAGE_PROCESS_START": "", "COVERAGE_PROCESS_CONFIG": ""}
    if not _has_module(sandbox, root, "pytest", env):
        return None
    with tempfile.TemporaryDirectory(prefix="proofofwork-python-run-") as directory:
        module, witness, run_env = _pytest_reporter(directory, env)
        args = ["-m", "pytest", "-q", "-p", module]
        coverage = None
        detail = ""
        if not collect_coverage or not _has_module(sandbox, root, "coverage", env):
            run = sandbox.run([python, *args], cwd=root, env=run_env)
            detail = "\ncoverage NOT verified (test-only or missing instrumentation)"
        else:
            config = os.path.join(directory, "coverage.ini")
            with open(config, "w", encoding="utf-8") as f:
                f.write("[run]\n")
            cov_path = os.path.join(directory, "coverage.json")
            run_env["COVERAGE_FILE"] = os.path.join(directory, "data")
            run = sandbox.run([python, "-m", "coverage", "run", "--rcfile", config,
                               "--source", root, *args], cwd=root, env=run_env)
            report = sandbox.run([python, "-m", "coverage", "json", "--rcfile", config,
                                  "-o", cov_path], cwd=root, env=run_env, timeout=120)
            coverage = _read_coverage_json(cov_path) if report.code == 0 and not report.timed_out else None
            if coverage is None:
                detail = "\ncoverage report unavailable/invalid: " + _tail(report)
        record = _load_record(witness)
        executed, problem, failed = _read_pytest_report(record)
        if problem:
            detail += "\n" + problem
        finished, code = _answer(run, record)
        if not finished:
            detail += f"\npytest did not finish (exit code {code})"
        return TestResult(ran=executed, passed=(run.code == code == 0 and not problem) if finished else None,
                          coverage=coverage, framework="pytest", raw=_tail(run) + detail,
                          failed_tests=failed[:100])


def _coverage_report(path: str) -> dict:
    from .suites import _unique

    def invalid_number(value):
        raise ValueError(f"invalid JSON number: {value}")

    with open(path, encoding="utf-8") as f:
        return json.load(f, object_pairs_hook=_unique, parse_constant=invalid_number)


def _percentage(summary: dict, files, total_key: str, covered_key: str, percent_key: str) -> float | None:
    """Check line counts per file and reconcile them with the reported project totals."""
    statements = hits = 0
    for counts in files:
        if not _valid_counts(counts, total_key, covered_key, percent_key):
            return None
        statements += counts[total_key]
        hits += counts[covered_key]
    if (not statements or not _valid_counts(summary, total_key, covered_key, percent_key)
            or statements != summary[total_key] or hits != summary[covered_key]):
        return None
    return float(summary[percent_key])


def _valid_counts(summary: dict, total_key: str, covered_key: str, percent_key: str) -> bool:
    total, covered, percent = (summary[k] for k in (total_key, covered_key, percent_key))
    if (type(total) is not int or type(covered) is not int or not 0 <= covered <= total <= sys.maxsize
            or type(percent) not in (int, float) or not 0 <= percent <= 100):
        return False
    missing = summary.get("missing_lines", total - covered)
    if type(missing) is not int or missing != total - covered:
        return False
    # Providers count a file with no executable lines as fully covered.
    expected = 100 * covered / total if total else 100
    # Istanbul truncates percentages to two decimal places.
    return math.isclose(percent, expected) or (percent_key == "pct" and percent == math.floor(expected * 100) / 100)


def _read_coverage_json(path: str) -> float | None:
    try:
        report = _coverage_report(path)
        if report["meta"]["branch_coverage"] is not False or not isinstance(report["files"], dict):
            return None
        files = (file["summary"] for file in report["files"].values())
        return _percentage(report["totals"], files, "num_statements", "covered_lines", "percent_covered")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


# --- JS/TS: vitest / jest ---
def _js_frameworks(root: str | None, package: dict) -> dict[str, list[tuple[str, ...]]]:
    """The runners that the first conclusive place names, with the settings of each different start."""
    deps = [*package.get("dependencies", {}), *package.get("devDependencies", {})]
    scripts = package.get("scripts", {})
    if found := js_scripts.started(scripts):
        return found
    for place in (deps, js_scripts.named(scripts)):
        if names := [name for name in js_scripts.RUNNERS if name in place]:
            return {name: [()] for name in names}
    # A wrapper such as react-scripts brings its own runner, which only a plugin's name gives away.
    words = " ".join((*deps, *scripts.values()))
    # Discovery from a commit has no trusted installed tree to consult.
    return {name: [()] for name in js_scripts.RUNNERS if name in words and root and _js_entry(root, name)}


def _js_folders(root: str):
    """The checked directory and its parents, up to the repository top."""
    for folder in (Path(root).resolve(), *Path(root).resolve().parents):
        yield folder
        if (folder / ".git").exists():
            return


def _js_entry(root: str, framework: str) -> Path | None:
    """The installed runner's own script, looked up the way Node does it. Nothing is downloaded."""
    for folder in _js_folders(root):
        package = folder / "node_modules" / framework
        try:
            entry = json.loads((package / "package.json").read_text(encoding="utf-8"))["bin"]
            script = (package / (entry if isinstance(entry, str) else entry[framework])).resolve()
            return script if script.is_relative_to(package.resolve()) and script.is_file() else None
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            return None
    return None


def _run_js(sandbox: Sandbox, root: str, *, collect_coverage: bool = True) -> TestResult | None:
    try:
        with open(os.path.join(root, "package.json"), encoding="utf-8") as f:
            pkg = json.load(f)
        frameworks = _js_frameworks(root, pkg)
    except js_scripts.UnknownScript as exc:
        return TestResult(ran=False, framework="js", raw=(
            f"cannot tell which suite the test script runs: {exc}; configure a test suite"))
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if not frameworks:
        return None
    framework, starts = "+".join(frameworks), next(iter(frameworks.values()))
    if len(frameworks) > 1:
        return TestResult(ran=False, framework=framework, raw=(
            "package.json names both Vitest and Jest; name the one to run in the test script, "
            "or configure a test suite for each"))
    if len(starts) > 1:
        return TestResult(ran=False, framework=framework, raw=(
            f"the test script starts {framework} with different settings; configure a test suite for each"))
    script, node = _js_entry(root, framework), shutil.which("node")
    if script is None or node is None:
        return TestResult(ran=False, framework=framework, raw=(
            "Node.js is not on PATH; install it and rerun" if node is None else
            f"{framework} is not installed in node_modules; run npm ci or your package manager's locked "
            "install, then rerun (Yarn Plug'n'Play is not supported)"))
    with tempfile.TemporaryDirectory(prefix="proofofwork-js-run-") as directory:
        witness = os.path.join(directory, "tests.json")
        cmd = [node, str(script), *(["run", "--reporter=json"] if framework == "vitest" else ["--json"])]
        cmd.extend((*starts[0], f"--outputFile={witness}"))
        if collect_coverage:
            cmd.extend(["--coverage", "--coverage.reporter=json-summary",
                        f"--coverage.reportsDirectory={directory}"] if framework == "vitest" else
                       ["--coverage", "--coverageReporters=json-summary",
                        f"--coverageDirectory={directory}"])
        else:
            cmd.append("--coverage.enabled=false" if framework == "vitest" else "--coverage=false")
        # Tests can start the project's installed tools, as they can under npm.
        tools = [str(folder / "node_modules/.bin") for folder in _js_folders(root)]
        run = sandbox.run(cmd, cwd=root, env={"PATH": os.pathsep.join((*tools, os.environ.get("PATH", "")))})
        executed, successful = _executed_js(witness)
        coverage = (_read_js_summary(os.path.join(directory, "coverage-summary.json"))
                    if collect_coverage and run.code == 0 and not run.timed_out else None)
        detail = "\ncoverage NOT verified (explicit test-only)" if not collect_coverage else ""
        if collect_coverage and coverage is None:
            detail += "\ncoverage report unavailable/invalid"
        if not executed or not successful:
            detail += "\nJS execution unavailable or report indicates failure"
        return TestResult(ran=executed, passed=(run.code == 0 and not run.timed_out and successful),
                          coverage=coverage, framework=framework, raw=_tail(run) + detail)


def _executed_js(path: str) -> tuple[bool, bool]:
    try:
        with open(path, encoding="utf-8") as f:
            report = json.load(f)
        passed, failed, suites_failed = (report[k] for k in
                                        ("numPassedTests", "numFailedTests", "numFailedTestSuites"))
        if not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0
                   for n in (passed, failed, suites_failed)):
            return False, False
        executed = passed + failed > 0  # totals also count skipped/todo tests
        return executed, (executed and report.get("success") is True
                          and failed == 0 and suites_failed == 0)
    except (OSError, ValueError, KeyError, TypeError):
        return False, False


def _read_js_summary(path: str) -> float | None:
    try:
        report = _coverage_report(path)
        total = report["total"]["lines"]
        files = (file["lines"] for name, file in report.items() if name != "total")
        return _percentage(total, files, "total", "covered", "pct")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
