"""Pytest plugin that records what each test did, whatever the exit code or edited reports say.

The runner copies this file outside the checked project and loads it with `-p`, so it uses only pytest
and the standard library. It shares a process with the code under test. It catches forced exit codes,
rewritten reports and tests that never finish, but it cannot contain code written to attack it.
"""
from __future__ import annotations

import json
import os
import unittest
from collections import Counter

import pytest

PATH_VARIABLE = "PROOFOFWORK_PYTEST_WITNESS"
_RAW = "proofofwork_raw"


class Reporter:
    def __init__(self, path: str | None, each: bool = False) -> None:
        self.path = path
        self.each = each  # xdist --dist=each: every worker runs every test
        self.collect_only = False
        self.expected: Counter[str] = Counter()
        self.finished: Counter[str] = Counter()
        self.raised: dict[tuple[str, str], BaseException] = {}
        self.phases: dict[tuple[object, str], list[str]] = {}
        self.retried: set[tuple[object, str]] = set()
        self.tests: dict[str, str] = {}
        self.failed: set[str] = set()
        self.rewritten: set[str] = set()
        self.deselected: list[str] = []
        self.collection_errors: set[str] = set()

    @pytest.hookimpl
    def pytest_sessionstart(self, session):
        self.collect_only = session.config.option.collectonly

    # The innermost wrappers see a problem before the project's own hooks can change it.
    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_make_collect_report(self, collector):
        outcome = yield
        if outcome.excinfo or outcome.get_result().failed:
            self.collection_errors.add(collector.nodeid)

    @pytest.hookimpl
    def pytest_collectreport(self, report):  # from an xdist worker
        if report.failed:
            self.collection_errors.add(report.nodeid)

    @pytest.hookimpl
    def pytest_deselected(self, items):
        self.deselected.extend(item.nodeid for item in items)

    @pytest.hookimpl
    def pytest_collection_finish(self, session):
        self.expected.update(item.nodeid for item in session.items)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        if self.each:
            self.expected.update(ids)
        else:
            self.expected |= Counter(ids)  # every worker collects the same tests and runs a share

    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_runtest_setup(self, item):
        self._keep(item, "setup", (yield))

    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_runtest_call(self, item):
        self._keep(item, "call", (yield))

    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_runtest_teardown(self, item):
        self._keep(item, "teardown", (yield))

    def _keep(self, item, when: str, outcome) -> None:
        if outcome.excinfo:
            self.raised[item.nodeid, when] = outcome.excinfo[1]

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        raised = self.raised.pop((item.nodeid, call.when), None)
        before = call.excinfo
        outcome = yield
        # pytest fills in unittest failures during the hook, so look on both sides of it. A hook may turn an
        # error into a skip, which is no evidence of success. It may not make the error disappear.
        excinfo = before or call.excinfo
        problem = excinfo.value if excinfo else raised
        if problem is None:
            raw = "passed"
        elif isinstance(problem, (pytest.skip.Exception, unittest.SkipTest)):
            raw = "skipped"
        elif isinstance(problem, pytest.xfail.Exception):
            raw = "xfailed"
        else:
            raw = "failed-as-marked" if item.get_closest_marker("xfail") else "failed"
        # Kept on the report itself, so it survives the trip from an xdist worker.
        setattr(outcome.get_result(), _RAW, raw)

    @pytest.hookimpl
    def pytest_runtest_logreport(self, report):
        if self.collect_only:
            return
        test = report.nodeid
        run = (getattr(report, "node", None), test)  # the xdist worker, if any
        if report.when == "setup":
            self.phases[run] = []
            self.retried.discard(run)
        if report.outcome == "rerun":  # pytest-rerunfailures starts another attempt
            self.retried.add(run)
            return
        raw = getattr(report, _RAW, None)
        if raw is None:  # a subtest or another plugin's extra report: only its failure matters
            if report.failed:
                self.failed.add(test)
            return
        expected_failure = (report.skipped and hasattr(report, "wasxfail")
                            and raw in ("xfailed", "failed-as-marked"))
        if raw.startswith("failed") and not report.failed and not expected_failure:
            self.rewritten.add(test)
        if report.failed or test in self.rewritten:
            self.failed.add(test)
        phase = "xfailed" if expected_failure else "skipped" if report.skipped else raw
        self.phases.setdefault(run, []).append(f"{report.when}:{phase}")
        if report.when == "teardown":
            self.finished[test] += 1
            result = self._outcome(self.phases[run])
            if self.tests.get(test) != "passed" or result == "not-run":
                self.tests[test] = result

    @staticmethod
    def _outcome(phases: list[str]) -> str:
        if "call:passed" in phases:
            return "passed"
        results = {phase.split(":")[1] for phase in phases}
        return "skipped" if "skipped" in results else "xfailed" if "xfailed" in results else "not-run"

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if self.path:
            for test in self.failed | {test for _, test in self.retried}:
                self.tests[test] = "failed"
            unfinished = set(self.expected - self.finished)
            unfinished.update(test for test, outcome in self.tests.items() if outcome == "not-run")
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "exitstatus": int(exitstatus), "tests": self.tests,
                           "rewritten": sorted(self.rewritten), "unfinished": sorted(unfinished),
                           "deselected": sorted(self.deselected),
                           "collection_errors": sorted(self.collection_errors)}, f)
        yield


def pytest_configure(config):
    # Removed from the environment so that pytest runs started by a test cannot overwrite the record.
    path = os.environ.pop(PATH_VARIABLE, None)
    config.pluginmanager.register(Reporter(
        None if hasattr(config, "workerinput") else path, config.getoption("dist", None) == "each"))
