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
from contextlib import contextmanager

import pytest

try:
    from _pytest.skipping import xfailed_key  # what pytest itself decided about an xfail marker
except ImportError:
    xfailed_key = None

try:
    _GROUP = BaseExceptionGroup
except NameError:  # Python 3.10 and older, where pytest itself brings the backport
    try:
        from exceptiongroup import BaseExceptionGroup as _GROUP
    except ImportError:
        _GROUP = ()

PATH_VARIABLE = "PROOFOFWORK_PYTEST_WITNESS"
_RAW = "proofofwork_raw"
_WORKER_ERRORS = "proofofwork_collection_errors"


class Innermost:
    """Wrappers that see a problem before the project's own hooks can change it."""

    def __init__(self) -> None:
        self.raised: dict[tuple[str, str], BaseException] = {}
        self.collection_errors: set[str] = set()

    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_make_collect_report(self, collector):
        outcome = yield
        if outcome.excinfo or outcome.get_result().failed:
            self.collection_errors.add(collector.nodeid)

    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_runtest_setup(self, item):
        yield from self._watch(item, "setup")

    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_runtest_call(self, item):
        yield from self._watch(item, "call")

    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_pyfunc_call(self, pyfuncitem):
        yield from self._watch(pyfuncitem, "call")

    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_runtest_teardown(self, item):
        yield from self._watch(item, "teardown")

    def _watch(self, item, when: str):
        self.raised.pop((item.nodeid, when), None)  # a plugin may run a test again
        outcome = yield
        # An inner hook may have seen a failed check that an outer one then turned into something else.
        if outcome.excinfo and not _failed_check(self.raised.get((item.nodeid, when))):
            self.raised[item.nodeid, when] = outcome.excinfo[1]


class Reporter:
    def __init__(self, path: str | None, each: bool = False) -> None:
        self.path = path
        self.each = each  # xdist --dist=each: every worker runs every test
        self.collect_only = False
        self.expected: Counter[str] = Counter()
        self.finished: Counter[str] = Counter()
        self.innermost = Innermost()
        self.phases: dict[tuple[object, str], list[str]] = {}
        self.retried: set[tuple[object, str]] = set()
        self.tests: dict[str, str] = {}
        self.failed: set[str] = set()
        self.rewritten: set[str] = set()
        self.deselected: list[str] = []

    @pytest.hookimpl
    def pytest_plugin_registered(self, plugin, manager):
        # The last wrapper registered with trylast is the innermost, so stay behind every new conftest.
        if plugin is not self.innermost:
            if manager.is_registered(self.innermost):
                manager.unregister(self.innermost)
            manager.register(self.innermost)

    @pytest.hookimpl
    def pytest_sessionstart(self, session):
        self.collect_only = session.config.option.collectonly

    @pytest.hookimpl
    def pytest_collectreport(self, report):  # from an xdist worker
        if report.failed:
            self.innermost.collection_errors.add(report.nodeid)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node):  # an xdist worker finished; its reports may have been edited
        self.innermost.collection_errors.update(getattr(node, "workeroutput", {}).get(_WORKER_ERRORS, []))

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

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        raised = self.innermost.raised.pop((item.nodeid, call.when), None)
        before = call.excinfo
        with _matcher_answers(item) as matched:
            outcome = yield
        # pytest fills in unittest failures during the hook, so look on both sides of it.
        excinfo = before or call.excinfo
        problem = excinfo.value if excinfo else raised
        # A hook may turn an error, such as an unreachable server, into a skip, which is no evidence of
        # success. It may not do that to a failed check or make an error disappear.
        if _failed_check(raised):
            problem = raised
        if problem is None:
            raw = "failed" if call.when == "call" and _strict_pass(item) else "passed"
        elif isinstance(problem, (pytest.skip.Exception, unittest.SkipTest)):
            raw = "skipped"
        elif isinstance(problem, pytest.xfail.Exception):
            raw = "xfailed"
        else:
            raw = ("failed-as-marked" if _expected(item, problem, matched)
                   else "failed" if _failed_check(problem) else "error")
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
        expected_failure = report.skipped and raw in ("xfailed", "failed-as-marked")
        allowed = expected_failure or (raw == "error" and report.skipped)
        if raw in ("failed", "failed-as-marked", "error") and not report.failed and not allowed:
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
        if hasattr(session.config, "workeroutput"):
            session.config.workeroutput[_WORKER_ERRORS] = sorted(self.innermost.collection_errors)
        if self.path:
            for test in self.failed | {test for _, test in self.retried}:
                self.tests[test] = "failed"
            unfinished = set(self.expected - self.finished)
            unfinished.update(test for test, outcome in self.tests.items() if outcome == "not-run")
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "exitstatus": int(exitstatus), "tests": self.tests,
                           "rootdir": str(session.config.rootpath),
                           "rewritten": sorted(self.rewritten), "unfinished": sorted(unfinished),
                           "deselected": sorted(self.deselected),
                           "collection_errors": sorted(self.innermost.collection_errors)}, f)
        yield


def _failed_check(problem: BaseException | None) -> bool:
    if isinstance(problem, _GROUP):  # such as from asyncio.TaskGroup
        return any(_failed_check(inner) for inner in problem.exceptions)
    return isinstance(problem, (AssertionError, pytest.fail.Exception))


def _strict_pass(item) -> bool:
    marked = item.stash.get(xfailed_key, None) if xfailed_key else None
    return bool(marked and marked.strict and not item.config.option.runxfail)


@contextmanager
def _matcher_answers(item):
    """Note what an xfail matcher such as pytest.RaisesExc tells pytest.

    A matcher may run project code that gives another answer the second time, so it cannot be asked again.
    """
    marked, answers = item.stash.get(xfailed_key, None) if xfailed_key else None, []
    matcher = marked.raises if marked else None
    if matcher is None or isinstance(matcher, (type, tuple)):
        yield answers
        return
    ask = matcher.matches

    def matches(problem, *args, **kwargs):
        answers.append(ask(problem, *args, **kwargs))
        return answers[-1]
    matcher.matches = matches
    try:
        yield answers
    finally:
        del matcher.matches


def _expected(item, problem: BaseException, matched: list[bool]) -> bool:
    """Whether an xfail marker that applies here covers this problem."""
    if item.config.option.runxfail:
        return False
    if xfailed_key is None:
        return item.get_closest_marker("xfail") is not None
    marked = item.stash.get(xfailed_key, None)
    if not marked:
        return False
    if isinstance(marked.raises, (type, tuple)):
        return isinstance(problem, marked.raises)
    return marked.raises is None or any(matched)


def pytest_configure(config):
    # Removed from the environment so that pytest runs started by a test cannot overwrite the record.
    path = os.environ.pop(PATH_VARIABLE, None)
    config.pluginmanager.register(Reporter(
        None if hasattr(config, "workerinput") else path, config.getoption("dist", None) == "each"))
