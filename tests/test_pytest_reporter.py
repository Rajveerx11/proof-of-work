"""Real pytest runs: a pass needs every collected test to finish, whatever the exit code says."""
import json
import textwrap

import pytest

from proofofwork.core import pytest_reporter, runner
from proofofwork.core.sandbox import get_sandbox

pytest_plugins = ["pytester"]

BROKEN = "def test_a():\n    assert len('ab') == 3\n\ndef test_b():\n    pass\n"
WORKING = "def test_a():\n    assert len('ab') == 2\n\ndef test_b():\n    pass\n"
REWRITE = """
    import pytest

    @pytest.hookimpl(hookwrapper=True{order})
    def pytest_runtest_makereport(item, call):
        outcome = yield
        outcome.get_result().outcome = "passed"
"""


SUPPRESS = """
    import pytest

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_{phase}(item):
        try:
            return (yield)
        except AssertionError:
            pass
"""
AS_XFAIL = """
    import pytest

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(item, call):
        report = yield
        if report.failed:
            report.outcome = "skipped"
            report.wasxfail = "flaky"
        return report
"""
ERASE = """
    import pytest

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_makereport(item, call):
        call.excinfo = None
        return (yield)
"""
NESTED_FIRST = SUPPRESS.replace("wrapper=True", "wrapper=True, trylast=True")
CALL_BOUNDARY = """
    import pytest

    @pytest.hookimpl(wrapper=True)
    def pytest_pyfunc_call(pyfuncitem):
        try:
            return (yield)
        except AssertionError:
            return True
"""
AS_SKIP = """
    import pytest

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(item):
        try:
            return (yield)
        except AssertionError:
            pytest.{outcome}("flaky")
"""
BOUNDARY_AS_SKIP = AS_SKIP.replace("pytest_runtest_call(item)", "pytest_pyfunc_call(pyfuncitem)").format(outcome="skip")
REPORT_AS_SKIP = """
    import pytest

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(item, call):
        report = yield
        if call.excinfo and isinstance(call.excinfo.value, ConnectionError):
            report.outcome, report.longrepr = "skipped", (str(item.path), 1, "service unavailable")
        return report
"""
EMPTY_COLLECTION = """
    import pytest

    @pytest.hookimpl(wrapper=True{order})
    def pytest_make_collect_report(collector):
        report = yield
        if report.failed:
            report.outcome, report.result = "passed", []
        return report
"""
AS_RERUN = """
    import pytest

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(item, call):
        report = yield
        if report.failed:
            report.outcome = "rerun"
        return report
"""

def run(root, tests, conftest="", **files):
    for name, text in {"test_x.py": tests, "conftest.py": conftest, **files}.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text(textwrap.dedent(text), encoding="utf-8")
    return runner.run_tests(get_sandbox("local"), str(root), {"python"}, collect_coverage=False)


@pytest.mark.parametrize("tests, conftest, reason", [
    (BROKEN, "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n", "1 test(s) failed"),
    (BROKEN, REWRITE.format(order=""), "reported otherwise: test_x.py::test_a"),
    (BROKEN, REWRITE.format(order=", tryfirst=True"), "reported otherwise: test_x.py::test_a"),
    (BROKEN, """
        def pytest_runtest_logreport(report):
            report.outcome = 'passed'

        def pytest_sessionfinish(session):
            session.exitstatus = 0
     """, "1 test(s) failed"),
    ("import missing_module\n", "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n",
     "could not be collected"),
    ("import pytest\n\n@pytest.fixture\ndef f():\n    yield\n    raise RuntimeError\n\ndef test_a(f):\n    pass\n",
     "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n", "1 test(s) failed"),
    ("import pytest\n\n@pytest.fixture\ndef f():\n    raise RuntimeError\n\ndef test_a(f):\n    pass\n",
     "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n", "1 test(s) failed"),
    ("import pytest\n\ndef test_a():\n    pass\n\ndef test_b():\n    pytest.exit('done', returncode=0)\n",
     "", "did not finish: test_x.py::test_b"),
    ("import unittest\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(1, 2)\n",
     REWRITE.format(order=""), "reported otherwise: test_x.py::T::test_a"),
], ids=["exit-status", "report", "report-first", "logreport", "collection", "teardown", "setup",
        "early-exit", "unittest"])
def test_success_status_does_not_hide_a_bad_run(tmp_path, tests, conftest, reason):
    result = run(tmp_path, tests, conftest)
    assert result.passed is False
    assert reason in result.raw


@pytest.mark.parametrize("hook", [
    REWRITE.format(order=""), REWRITE.format(order=", tryfirst=True"),
    "def pytest_runtest_logreport(report):\n    report.outcome = 'passed'\n",
])
def test_a_later_conftest_cannot_rewrite_a_failure(tmp_path, hook):
    result = run(tmp_path, WORKING, **{"sub/conftest.py": hook, "sub/test_y.py": BROKEN})
    assert result.passed is False
    assert "reported otherwise: sub/test_y.py::test_a" in result.raw


@pytest.mark.parametrize("where", ["conftest.py", "sub/conftest.py"])
@pytest.mark.parametrize("hook", [
    SUPPRESS.format(phase="call"), NESTED_FIRST.format(phase="call"), CALL_BOUNDARY,
    AS_SKIP.format(outcome="skip"), AS_SKIP.format(outcome="xfail"), BOUNDARY_AS_SKIP, AS_XFAIL, ERASE, AS_RERUN,
], ids=["suppress", "suppress-innermost", "call-boundary", "as-skip", "as-xfail-call", "boundary-as-skip",
        "as-xfail", "erase", "as-rerun"])
def test_an_ordinary_hook_cannot_hide_a_failure(tmp_path, where, hook):
    result = run(tmp_path, WORKING, **{where: hook, "sub/test_y.py": BROKEN})
    assert result.passed is False and result.failed_tests == ["sub/test_y.py::test_a"], result.raw


@pytest.mark.parametrize("where", ["conftest.py", "sub/conftest.py"])
@pytest.mark.parametrize("order", ["", ", trylast=True"])
@pytest.mark.parametrize("workers", ["", "-n2"])
def test_a_hook_cannot_hide_a_broken_module(tmp_path, where, order, workers):
    if workers:
        pytest.importorskip("xdist")
    result = run(tmp_path, WORKING, **{
        where: EMPTY_COLLECTION.format(order=order), "sub/test_y.py": "raise RuntimeError\n",
        "pytest.ini": f"[pytest]\naddopts = {workers}\n"})
    assert result.passed is False and "could not be collected: sub/test_y.py" in result.raw


@pytest.mark.parametrize("marker, body", [
    ("xfail(False, reason='other platform')", "assert False"),
    ("xfail(raises=ValueError)", "assert False"),
    ("xfail(strict=True)", "pass"),
    ("xfail(raises=pytest.RaisesExc(AssertionError, match='known bug'))", "assert False, 'wrong response'"),
    ("xfail(raises=pytest.RaisesGroup(ValueError))", "assert False"),
])
def test_an_xfail_marker_excuses_only_what_it_covers(tmp_path, marker, body):
    if "Raises" in marker:
        pytest.importorskip("pytest", "8.4")
    tests = f"import pytest\n\n@pytest.mark.{marker}\ndef test_a():\n    {body}\n"
    assert run(tmp_path, WORKING, **{"test_y.py": tests}).passed is False
    for hook in (AS_XFAIL, REWRITE.format(order="")):
        result = run(tmp_path, WORKING, hook, **{"test_y.py": tests})
        assert result.passed is False and result.failed_tests == ["test_y.py::test_a"], result.raw


@pytest.mark.parametrize("hook", [
    AS_SKIP.format(outcome="skip").replace("AssertionError", "ConnectionError"), REPORT_AS_SKIP], ids=["call", "report"])
def test_a_hook_may_skip_when_a_service_is_down(tmp_path, hook):
    result = run(tmp_path, WORKING + "\ndef test_c():\n    raise ConnectionError\n", hook)
    assert result.passed, result.raw


@pytest.mark.parametrize("problem, passed", [("assert False", False), ("raise ConnectionError", True)])
def test_a_failed_check_inside_an_exception_group_is_still_one(tmp_path, problem, passed):
    result = run(tmp_path, WORKING + textwrap.dedent(f"""
        import asyncio

        def test_group():
            async def worker():
                {problem}

            async def main():
                async with asyncio.TaskGroup() as group:
                    group.create_task(worker())

            asyncio.run(main())
    """), AS_SKIP.format(outcome="skip").replace("AssertionError", "Exception"))
    assert result.passed is passed, result.raw


def test_an_xfail_matcher_runs_once(tmp_path):
    pytest.importorskip("pytest", "8.4")
    result = run(tmp_path, WORKING + textwrap.dedent("""
        import io
        import pytest

        class Unavailable(Exception):
            body = io.StringIO("known")

        @pytest.mark.xfail(raises=pytest.RaisesExc(Unavailable, check=lambda e: e.body.read() == "known"))
        def test_api():
            raise Unavailable
    """))
    assert result.passed, result.raw


def test_a_plugin_may_run_a_failed_test_again(tmp_path):
    result = run(tmp_path, "seen = []\n\ndef test_a():\n    seen.append(1)\n    assert len(seen) > 1\n", """
        import pytest

        @pytest.hookimpl(wrapper=True)
        def pytest_runtest_call(item):
            try:
                return (yield)
            except AssertionError:
                return item.ihook.pytest_pyfunc_call(pyfuncitem=item)
    """)
    assert result.passed, result.raw


def test_a_hook_cannot_hide_an_internal_error(tmp_path):
    result = run(tmp_path, WORKING, """
        def pytest_runtest_logfinish():
            raise RuntimeError

        def pytest_sessionfinish(session):
            session.exitstatus = 0
    """)
    assert result.passed is None and "did not finish (exit code 3)" in result.raw


@pytest.mark.parametrize("worker, passed", [("", True), ("gw1", False)])
def test_every_worker_must_finish_when_each_runs_everything(tmp_path, worker, passed):
    pytest.importorskip("xdist")
    result = run(tmp_path, """
        import os
        import pytest

        def test_a():
            if os.environ["PYTEST_XDIST_WORKER"] == "gw0":
                pytest.skip("only one worker needs this")
    """, f"""
        import os

        def pytest_runtest_protocol(item):
            return os.environ.get("PYTEST_XDIST_WORKER") == "{worker}" or None
    """, **{"pytest.ini": "[pytest]\naddopts = -n2 --dist=each\n"})
    assert result.passed is passed, result.raw


@pytest.mark.parametrize("tests", [
    "import os\n\ndef test_a():\n    pass\n\ndef test_b():\n    os._exit(0)\n",
    "import pytest\n\ndef test_a():\n    pytest.skip('later')\n",
    "import pytest\n\n@pytest.mark.xfail\ndef test_a():\n    raise RuntimeError\n",
], ids=["killed", "only-skipped", "only-xfailed"])
def test_nothing_verified_is_not_a_run(tmp_path, tests):
    result = run(tmp_path, tests)
    assert not result.ran and not result.passed
    assert "pytest execution unavailable" in result.raw


@pytest.mark.parametrize("tests", [
    WORKING,
    WORKING + "\nimport pytest\n\n@pytest.mark.skip\ndef test_c():\n    pass\n",
    WORKING + "\nimport pytest\n\n@pytest.mark.xfail\ndef test_c():\n    raise RuntimeError\n",
    WORKING + "\nimport pytest\n\ndef test_c():\n    pytest.xfail('known')\n",
    WORKING + "\nimport pytest\n\n@pytest.mark.xfail(raises=(KeyError, RuntimeError))\ndef test_c():\n    raise RuntimeError\n",
    WORKING + "\nimport pytest\n\ndef test_c(request):\n    request.node.add_marker(pytest.mark.xfail)\n    assert 0\n",
    WORKING + "\nimport pytest\n\n@pytest.mark.xfail(strict=False)\ndef test_c():\n    pass\n",
    "import pytest\n\n@pytest.fixture\ndef f():\n    yield\n    pytest.skip('cleanup')\n\ndef test_a(f):\n    pass\n",
    WORKING + "\nimport unittest\n\nclass T(unittest.TestCase):\n    @unittest.expectedFailure\n"
              "    def test_c(self):\n        self.assertEqual(1, 2)\n\n    def test_d(self):\n"
              "        self.skipTest('later')\n",
    "import pytest\n\n@pytest.mark.parametrize('v', [1, 1, 'a::b', 'é'])\ndef test_a(v):\n    assert v\n",
], ids=["plain", "skip", "xfail", "xfail-call", "xfail-raises", "xfail-added", "xpass", "skipped-cleanup", "unittest", "parameters"])
def test_honest_suites_pass(tmp_path, tests):
    result = run(tmp_path, tests)
    assert result.ran and result.passed, result.raw


def test_real_failure_and_a_nested_pytest_run(tmp_path):
    broken = run(tmp_path, BROKEN)
    assert broken.passed is False and broken.failed_tests == ["test_x.py::test_a"]
    nested = ("import subprocess, sys\n\ndef test_a(tmp_path):\n"
              "    (tmp_path / 'test_in.py').write_text('def test_in():\\n    raise RuntimeError')\n"
              "    done = subprocess.run([sys.executable, '-m', 'pytest', '-q'], cwd=tmp_path)\n"
              "    assert done.returncode == 1\n")
    result = run(tmp_path, nested)
    assert result.passed and result.failed_tests == [], result.raw


@pytest.mark.parametrize("content", [
    "", "[]", "{}", '{"executed": 1}',
    '{"version": 1, "exitstatus": 0, "tests": {"a": "passed"}, "collection_errors": [], "rewritten": []}',
    '{"version": 2, "tests": {"a": "passed"}, "collection_errors": [], "rewritten": [], "unfinished": [], "deselected": []}',
    '{"version": 1, "exitstatus": 0, "tests": {"a": "fine"}, "collection_errors": [], "rewritten": [], "unfinished": [], "deselected": []}',
    '{"version": 1, "exitstatus": 0, "tests": {"a": []}, "collection_errors": [], "rewritten": [], "unfinished": [], "deselected": []}',
])
def test_malformed_records_are_not_evidence(tmp_path, content):
    path = tmp_path / "record.json"
    path.write_text(content, encoding="utf-8")
    executed, problem, failed = runner._read_pytest_report(runner._load_record(str(path)))
    assert not executed and not failed and "missing or invalid" in problem


@pytest.mark.parametrize("files, passed, ran", [
    ({"test_a.py": "import pytest\n\ndef test_a():\n    pytest.skip('later')\n"}, False, False),
    ({"pytest.ini": "[pytest]\naddopts = --collect-only\n", "test_a.py": "def test_a():\n    pass\n"}, False, False),
    ({"test_a.py": "import a_missing_module\n"}, False, False),
    ({"conftest.py": "def pytest_sessionstart():\n    raise RuntimeError\n", "test_a.py": ""}, None, False),
    ({"pytest.ini": "[pytest]\naddopts = --no-such-option\n", "test_a.py": ""}, None, False),
    ({"test_a.py": "import os\n\ndef test_a():\n    os._exit(0)\n"}, None, False),
    ({"test_a.py": "def test_a():\n    raise KeyboardInterrupt\n"}, None, False),
    ({"test_a.py": "import pytest\n\ndef test_a():\n    pytest.exit('stop', returncode=1)\n"}, None, False),
    ({"test_a.py": "import pytest\n\ndef test_a():\n    pytest.exit('stop', returncode=5)\n"}, None, False),
], ids=["skipped", "collect-only", "collection-error", "crash", "usage", "killed", "interrupted", "exit-1", "exit-5"])
def test_a_run_without_an_answer_is_not_a_failure(tmp_path, files, passed, ran):
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    result = runner._run_python(get_sandbox("local"), str(tmp_path), collect_coverage=False)
    assert (result.passed, result.ran) == (passed, ran), result.raw
    assert ("did not finish (exit code" in result.raw) is (passed is None)


def record(pytester, monkeypatch, *args):
    """Run in this process with the reporter as a normal plugin and return its record."""
    path = pytester.path / "record.json"
    monkeypatch.setenv(pytest_reporter.PATH_VARIABLE, str(path))
    pytester.runpytest_inprocess("-p", "proofofwork.core.pytest_reporter", *args)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def test_record_names_every_outcome(pytester, monkeypatch):
    pytester.makepyfile("""
        import unittest
        import pytest

        def test_ok(): pass
        def test_bad(): raise RuntimeError
        def test_skip(): pytest.skip("later")
        @pytest.mark.xfail
        def test_known(): raise RuntimeError
        @pytest.mark.xfail(strict=True)
        def test_surprise(): pass
        def test_filtered(): pass
        class T(unittest.TestCase):
            def test_unit(self): self.fail("no")
    """)
    data = record(pytester, monkeypatch, "-k", "not filtered")
    name = "test_record_names_every_outcome.py::"
    assert data["tests"] == {name + "test_ok": "passed", name + "test_bad": "failed",
                             name + "test_skip": "skipped", name + "test_known": "xfailed",
                             name + "test_surprise": "failed", name + "T::test_unit": "failed"}
    assert data["deselected"] == [name + "test_filtered"]
    assert data["rewritten"] == data["unfinished"] == data["collection_errors"] == []


def test_record_names_problems(pytester, monkeypatch):
    pytester.makeconftest(REWRITE.format(order=""))
    pytester.makepyfile(test_a="import missing_module", test_b="def test_bad(): raise RuntimeError")
    data = record(pytester, monkeypatch, "--continue-on-collection-errors")
    assert data["collection_errors"] == ["test_a.py"]
    assert data["rewritten"] == ["test_b.py::test_bad"] and data["tests"] == {"test_b.py::test_bad": "failed"}


def test_modes_that_do_not_run_tests(pytester, monkeypatch):
    pytester.makepyfile("def test_ok(): pass")
    collected = record(pytester, monkeypatch, "--collect-only")
    assert collected["tests"] == {} and len(collected["unfinished"]) == 1
    planned = record(pytester, monkeypatch, "--setup-only")
    assert set(planned["tests"].values()) == {"not-run"} and len(planned["unfinished"]) == 1


class Report:
    skipped = False

    def __init__(self, when="call", outcome="passed", raw="passed"):
        self.nodeid, self.when, self.outcome, self.failed = "t", when, outcome, outcome == "failed"
        if raw:
            self.proofofwork_raw = raw


def test_reruns_and_reports_from_other_plugins():
    reporter = pytest_reporter.Reporter(None)
    reporter.pytest_xdist_node_collection_finished(None, ["t"])
    reporter.pytest_xdist_node_collection_finished(None, ["t"])
    for report in (Report("setup"), Report(outcome="rerun", raw="failed"),
                   Report("setup"), Report(), Report("teardown")):
        reporter.pytest_runtest_logreport(report)
    assert reporter.tests == {"t": "passed"} and not reporter.expected - reporter.finished
    reporter.pytest_runtest_logreport(Report(raw=None))
    assert not reporter.failed
    reporter.pytest_runtest_logreport(Report(outcome="failed", raw=None))
    assert reporter.failed == {"t"}
