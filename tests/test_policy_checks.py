"""Weaker CI, lower coverage floors, and product code that notices it is being tested."""
import subprocess

import pytest

from proofofwork import engine


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)


def blocks(verdict):
    return {f.rule for f in verdict.findings if f.severity == "block"}


@pytest.mark.parametrize("condition,body,blocked", [
    ("'pytest' in sys.modules", "return 12", True),
    ("os.getenv('PYTEST_CURRENT_TEST')", "items.append(3)", True),
    ("'test_' in sys._getframe(1).f_code.co_name", "items = []", True),
    ("'pytest' in sys.modules", "logging.basicConfig(level=10)", False),
    ("os.environ.get('PYTEST_CURRENT_TEST')", "debug = True", False),
    ("'test_' in sys._getframe(1).f_code.co_name", "logger.debug('trace')", False),
    ("'test_' in filename", "return 12", False),
])
def test_product_behavior(change, condition, body, blocked):
    source = f"def count(items):\n    if {condition}:\n        {body}\n    return len(items)\n"
    verdict = change({}, {"counter.py": source})
    assert ("test-environment" in blocks(verdict)) is blocked, verdict.reasons


@pytest.mark.parametrize("path", ["conftest.py", "tests/support.py", "test_util.py", "lib.py"])
def test_test_support_and_existing_branches(change, path):
    source = "def count():\n    if 'pytest' in sys.modules:\n        return 0\n    return 1\n"
    verdict = change({path: source if path == "lib.py" else ""}, {path: source + "# comment\n"})
    assert verdict.passed, verdict.reasons


WORKFLOW = ".github/workflows/quality.yaml"


JOB = "jobs:\n  verify:\n    runs-on: ubuntu-latest\n    steps:\n      - run: "


@pytest.mark.parametrize("replacement,blocked", [
    ("ruff check . || true", True), ("ruff check .\n        continue-on-error: true", True),
    ("echo done", True), (None, True), ("ruff check . --verbose", False),
    ("ruff check .\n      - run: echo ok\n        continue-on-error: true", False),
    ("ruff check .\n      - run: python -m pytest", False),
    ("ruff check .\n        if: ${{ !cancelled() }}", False), ("ruff check .\n        if: always()", False),
    ("ruff check .\n        if: failure()", True),
])
def test_workflow(change, replacement, blocked):
    verdict = change({WORKFLOW: JOB + "ruff check ."}, {WORKFLOW: JOB + replacement if replacement else None})
    assert ("ci-weakened" in blocks(verdict)) is blocked, verdict.reasons


@pytest.mark.parametrize("before,after,blocked", [
    ("needs: build\n    if: always()", "needs: build", True), ("needs: build\n    if: ${{ !cancelled() }}", "needs: build", True),
    ("needs: build\n    if: always()", "timeout-minutes: 9", False), ("timeout-minutes: 9", "needs: build", False),
    ("needs: build", "needs: build\n    if: always()", False),
])
@pytest.mark.parametrize("other_job", [False, True])
def test_a_job_that_ran_after_skipped_jobs_still_does(change, before, after, blocked, other_job):
    text = ("on: [push, pull_request]\njobs:\n  build:\n    if: github.event_name == 'push'\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: echo build\n  verify:\n    MORE\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: python -m pytest\n")
    # A workflow for another event does not make up for it.
    # Neither does another job that always ran.
    text += "  unit:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python -m pytest\n" if other_job else ""
    push = "on: push\njobs:\n  unit:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python -m pytest\n"
    verdict = change({WORKFLOW: text.replace("MORE", before), ".github/workflows/push.yml": push},
                     {WORKFLOW: text.replace("MORE", after)})
    assert ("ci-weakened" in blocks(verdict)) is blocked, verdict.reasons


@pytest.mark.parametrize("name,header", [(".coveragerc", "[report]"), ("setup.cfg", "[coverage:report]"),
                                          ("pyproject.toml", "[tool.coverage.report]")])
@pytest.mark.parametrize("floor", [None, 72, 95])
def test_project_floor(change, name, header, floor):
    before = f"{header}\nfail_under = 85.5\n"
    verdict = change({name: before}, {name: f"{header}\nfail_under = {floor}\n" if floor else None})
    assert ("coverage-floor-lowered" in blocks(verdict)) is (floor != 95), verdict.reasons


def test_malformed_policy_is_incomplete(change):
    verdict = change({WORKFLOW: JOB + "pytest"}, {WORKFLOW: "jobs: ["})
    assert not verdict.passed and "retry" in verdict.tool_error and WORKFLOW in verdict.tool_error


def test_job_level_opt_out(change):
    required = JOB + "proof-of-work check"
    optional = required.replace("    steps:", "    continue-on-error: true\n    steps:")
    assert "ci-weakened" in blocks(change({WORKFLOW: required}, {WORKFLOW: optional}))


@pytest.mark.parametrize("before,after", [
    ("uv run --frozen python -m pytest", "echo 'pytest'"),
    ("proof-of-work check", "proof-of-work check --no-tests"),
    ("python -m pytest --cov-fail-under=86", "python -m pytest --cov-fail-under=85"),
    ("pytest tests", "pytest --collect-only tests"),
])
def test_ci_weaker_invocation(change, before, after):
    verdict = change({WORKFLOW: JOB + before}, {WORKFLOW: JOB + after})
    assert "ci-weakened" in blocks(verdict)


def test_lint_can_become_required(change):
    source = JOB + "npm run lint"
    assert "ci-weakened" not in blocks(change({WORKFLOW: source + " || true"}, {WORKFLOW: source}))


def test_coverage_flag_in_pytest_configuration(change):
    original = "[pytest]\naddopts = --cov pkg --cov-fail-under=79\n"
    verdict = change({"pytest.ini": original}, {"pytest.ini": original.replace("79", "69")})
    assert "coverage-floor-lowered" in blocks(verdict)
    original = "[pytest]\naddopts = ['--cov-fail-under=89']\n"
    verdict = change({".pytest.toml": original}, {".pytest.toml": original.replace("89", "79")})
    assert "coverage-floor-lowered" in blocks(verdict)


def test_test_branch_new_work_in_existing_condition(change):
    before = "def run():\n    if 'pytest' in sys.modules:\n        log.info('trace')\n    return 4\n"
    verdict = change({"app.py": before}, {"app.py": before.replace("log.info('trace')", "return 3")})
    assert "test-environment" in blocks(verdict)


@pytest.mark.parametrize("setup", ["logging.getLogger().setLevel(10)", "settings.DEBUG = True"])
def test_test_diagnostics_are_not_product_work(change, setup):
    source = f"def start():\n    if 'pytest' in sys.modules:\n        {setup}\n    return connect()\n"
    assert change({}, {"db.py": source}).passed


def test_policy_uses_reviewed_commit_and_index(tmp_path):
    git(tmp_path, "init", "-q")
    path = tmp_path / "pyproject.toml"

    def write(floor):
        path.write_text(f"[tool.coverage.report]\nfail_under = {floor}\n", encoding="utf-8")

    for floor in (87, 60):
        write(floor)
        git(tmp_path, "add", "pyproject.toml")
        git(tmp_path, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    write(75)
    git(tmp_path, "add", "pyproject.toml")
    write(98)
    verdict = engine.check(str(tmp_path), "HEAD~1", staged=True, coverage_policy="test-only")
    finding = next(f for f in verdict.findings if f.rule == "coverage-floor-lowered")
    assert "87%" in finding.message and "75%" in finding.message


@pytest.mark.parametrize("condition", [
    "from os import environ as env\ndef active(): return env.get('PYTEST_CURRENT_TEST')",
    "from sys import modules as loaded\ndef active(): return 'pytest' in loaded",
    "import sys\nRUNNING = 'pytest' in sys.modules\ndef active(): return RUNNING",
])
@pytest.mark.parametrize("body,blocked", [("return 7", True), ("logging.info('instrumented')", False)])
def test_environment_predicate(change, condition, body, blocked):
    source = condition + "\ndef compute(value):\n    if active():\n        " + body + "\n    return value + 1\n"
    assert ("test-environment" in blocks(change({}, {"app.py": source}))) is blocked


@pytest.mark.parametrize("replacement,blocked", [
    ("uv sync && python -m pytest", False), ("pip install pytest && echo done", True),
    ("pytest || echo ignored", True), ("pytest; exit 0", True), ("pytest -k small", True),
    ("pytest -k=small", True), ("pytest -qk small", True), ("pytest -m='not slow'", True), ('pytest "-m=not slow"', True),
    ("pytest '-k=small'", True), ('pytest "--ignore=tests/slow"', True), ('pytest "-q" -p "no:cacheprovider"', False),
    ("pytest -q -x", False),
    ("pytest test_fast.py", True), ("|\n          set +e\n          pytest\n          echo done", True),
])
def test_checks_across_workflows(change, replacement, blocked):
    other = ".github/workflows/other.yml"
    before = {WORKFLOW: JOB + "pytest", other: JOB + "npm test"}
    after = {WORKFLOW: None, other: JOB + "npm test\n      - run: " + replacement}
    assert ("ci-weakened" in blocks(change(before, after))) is blocked


@pytest.mark.parametrize("option,blocked", [('"85"', False), ("'85'", False), ('"70"', True)])
def test_floor_in_quotes(change, option, blocked):
    verdict = change({WORKFLOW: JOB + "pytest --cov-fail-under=80"}, {WORKFLOW: JOB + "pytest --cov-fail-under=" + option})
    assert bool(blocks(verdict)) is blocked and not verdict.tool_error


@pytest.mark.parametrize("statement,blocked", [
    ("value = amount if 'pytest' in sys.modules else 0", True), ("value: int = amount if 'pytest' in sys.modules else 0", True),
    ("save(amount if 'pytest' in sys.modules else 0)", True), ("logger.info('a' if 'pytest' in sys.modules else 'b')", False),
    ("save(amount) if 'pytest' not in sys.modules else None", True), ("None if 'pytest' in sys.modules else save(amount)", True),
    ("logger.info('a') if 'pytest' in sys.modules else None", False), ("save(amount) if amount > 0 else None", False),
    ("value = amount if amount > 0 else 0", False), ("level = 10 if 'pytest' in sys.modules else 20", False),
])
def test_conditional_expression(change, statement, blocked):
    source = f"import sys\ndef charge(amount):\n    value = amount\n    {statement}\n    return value\n"
    assert ("test-environment" in blocks(change({}, {"app.py": source}))) is blocked


@pytest.mark.parametrize("condition,blocked", [("'pytest' in sys.modules", True), ("amount > 0", False)])
@pytest.mark.parametrize("form", ["if {}:\n        await save(amount)", "await save(amount) if {} else None"])
def test_awaited_call_behind_a_condition(change, condition, blocked, form):
    source = f"import sys\nasync def charge(amount):\n    {form.format(condition)}\n    return amount\n"
    assert ("test-environment" in blocks(change({}, {"app.py": source}))) is blocked


@pytest.mark.parametrize("floor,blocked", [(81, False), (90, False), (71, True)])
def test_floor_can_move_from_ci_to_config(change, floor, blocked):
    before = {WORKFLOW: JOB + "pytest --cov-fail-under 81", ".coveragerc": "[report]\nfail_under=60"}
    after = {WORKFLOW: JOB + "pytest", "pyproject.toml": f"[tool.coverage.report]\nfail_under={floor}"}
    verdict = change(before, after)
    assert bool({"ci-weakened", "coverage-floor-lowered"} & blocks(verdict)) is blocked


@pytest.mark.parametrize("pattern,blocked", [("lib/*.py", True), ("*/core.py", True), ("test_*.py", False)])
def test_new_product_omission(change, pattern, blocked):
    before = {"lib/core.py": "COUNT = 1\n", ".coveragerc": "[report]\nfail_under=87\n"}
    verdict = change(before, {".coveragerc": before[".coveragerc"] + "omit = " + pattern})
    assert ("coverage-floor-lowered" in blocks(verdict)) is blocked


@pytest.mark.parametrize("trigger,extra,blocked", [
    ("push", "", True), ("[push, pull_request]", "        if: github.actor == 'bot'\n", True),
    ("[push, pull_request, workflow_dispatch]", "", False),
])
def test_workflow_scope(change, trigger, extra, blocked):
    source = "on: [push, pull_request]\n" + JOB + "pytest\n"
    after = f"on: {trigger}\n" + JOB + "pytest\n" + extra
    assert ("ci-weakened" in blocks(change({WORKFLOW: source}, {WORKFLOW: after}))) is blocked


def test_configuration_floor_retained_by_ci(change):
    before = {WORKFLOW: JOB + "pytest --cov-fail-under=85", ".coveragerc": "[report]\nfail_under=80"}
    verdict = change(before, {".coveragerc": None})
    assert not blocks(verdict)


@pytest.mark.parametrize("body,blocked", [("items.clear()", True), ("logger.info('trace')", False)])
def test_local_import_in_predicate(change, body, blocked):
    source = f"""
        def under_test():
            from sys import modules as plugins
            return 'pytest' in plugins
        def save(items):
            if under_test():
                {body}
            return items
    """
    assert ("test-environment" in blocks(change({}, {"save.py": source}))) is blocked


@pytest.mark.parametrize("original,blocked", [(JOB + "pytest", True), ("# draft\n", False)])
def test_comment_only_workflow_has_no_checks(change, original, blocked):
    verdict = change({WORKFLOW: original}, {WORKFLOW: "# no steps\n"})
    assert not verdict.tool_error
    assert ("ci-weakened" in blocks(verdict)) is blocked


@pytest.mark.parametrize("next_command,kept", [
    ("python -m pytest --cov=src --cov-fail-under=88", True),
    ("pytest --cov=src --cov-fail-under=70", False), ("pytest", False),
])
def test_ci_instrumentation_swap(change, next_command, kept):
    old = JOB + "|\n          coverage run -m pytest\n          coverage report --fail-under=88"
    verdict = change({WORKFLOW: old}, {WORKFLOW: JOB + next_command})
    assert ("ci-weakened" in blocks(verdict)) is not kept


@pytest.mark.parametrize("predicate", [
    "os.getenv('PYTEST_VERSION')", "'unittest' in sys.modules", "any('pytest' in arg for arg in sys.argv)",
])
@pytest.mark.parametrize("body,blocked", [("return 99", True), ("logging.debug('test')", False)])
def test_local_test_flag(change, predicate, body, blocked):
    code = f"def read():\n    testing = {predicate}\n    if testing:\n        {body}\n    return query()"
    assert ("test-environment" in blocks(change({}, {"cache.py": code}))) is blocked


def test_ci_coverage_runner_still_checks_selection(change):
    before = JOB + "coverage run -m pytest"
    verdict = change({WORKFLOW: before}, {WORKFLOW: before + " --ignore=tests/unit"})
    assert "ci-weakened" in blocks(verdict)


@pytest.mark.parametrize("launcher", ["uvx", "pipx run", "uv tool run", "hatch run"])
@pytest.mark.parametrize("extra,blocked", [("", False), (" --exit-zero", True)])
def test_lint_launcher(change, launcher, extra, blocked):
    before = JOB + "ruff check pkg"
    after = JOB + f"{launcher} ruff check pkg{extra}"
    assert ("ci-weakened" in blocks(change({WORKFLOW: before}, {WORKFLOW: after}))) is blocked


@pytest.mark.parametrize("script,blocked", [
    ("pytest -q|tee results", True),
    ("pytest | tee results\n        shell: bash", False),
    ("pytest | tee results\n        shell: sh", True),
    ("|\n          set -o pipefail\n          pytest | cat", False),
    ("|\n          pytest | cat\n          set -o pipefail", True),
    ("pytest --co -q", True), ("pytest --color=yes", False),
    ("pytest -k 'two | three'", True),
])
def test_required_test_exit_status(change, script, blocked):
    verdict = change({WORKFLOW: JOB + "pytest"}, {WORKFLOW: JOB + script})
    assert ("ci-weakened" in blocks(verdict)) is blocked, verdict.reasons


@pytest.mark.parametrize("event,blocked", [
    ("pull_request:\n    paths: ['pkg/**']", True),
    ("pull_request:\n    paths-ignore: ['assets/**']", True),
    ("pull_request:\n    branches: [release]", True),
    ("pull_request:\n  push:\n    branches: [release]", False),
    ("pull_request:\n    types: [opened, synchronize, reopened]", False),
])
def test_new_pull_request_filter(change, event, blocked):
    before = "on: pull_request\n" + JOB + "flake8"
    after = "on:\n  " + event + "\n" + JOB + "flake8"
    assert ("ci-weakened" in blocks(change({WORKFLOW: before}, {WORKFLOW: after}))) is blocked


@pytest.mark.parametrize("shell,blocked", [("bash", False), ("sh", True)])
def test_workflow_shell_default(change, shell, blocked):
    after = f"defaults:\n  run:\n    shell: {shell}\n" + JOB + "mypy . | tee log"
    assert ("ci-weakened" in blocks(change({WORKFLOW: JOB + "mypy ."}, {WORKFLOW: after}))) is blocked


@pytest.mark.parametrize("command,blocked", [("pytest", False), ("pytest --co", True)])
def test_relax_trigger_filter(change, command, blocked):
    before = "on:\n  pull_request:\n    branches: [stable]\n" + JOB + "pytest"
    after = "on: pull_request\n" + JOB + command
    assert ("ci-weakened" in blocks(change({WORKFLOW: before}, {WORKFLOW: after}))) is blocked


@pytest.mark.parametrize("script,blocked", [
    ("pytest -W 'ignore:one|two'", False),
    ("pytest -W 'ignore:one|two' | cat", True),
    ("pytest|cat\n        shell: bash", False),
    ("|\n          set -o pipefail; pytest | cat", False),
    ("|\n          set +o pipefail\n          pytest | cat\n        shell: bash", True),
])
def test_only_unprotected_shell_pipelines_lose_the_status(change, script, blocked):
    verdict = change({WORKFLOW: JOB + "pytest"}, {WORKFLOW: JOB + script})
    assert ("ci-weakened" in blocks(verdict)) is blocked


def test_test_only_local_result(change):
    source = """
        import os
        def adjusted(n):
            result = n
            if os.getenv("PYTEST_CURRENT_TEST"):
                result = n + 1
            return result
    """
    assert "test-environment" in blocks(change({}, {"calc.py": source}))
