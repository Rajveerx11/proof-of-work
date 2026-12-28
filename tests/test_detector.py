"""Exercises each detector check against hand-built Diff objects, plus a live git roundtrip."""
from __future__ import annotations

import shutil
import subprocess

import pytest

from proofofwork.core.detector import ALL_CHECKS, asserts, fake_pass, mocks, tests_integrity
from proofofwork.core.gitdiff import collect_diff
from proofofwork.types import Diff, DiffFile, Severity


def _f(**kw) -> DiffFile:
    kw.setdefault("status", "M")
    return DiffFile(**kw)


def _rules(findings):
    return {(x.rule, x.severity) for x in findings}


def test_all_checks_are_exactly_four():
    assert ALL_CHECKS == [tests_integrity.check, fake_pass.check, asserts.check, mocks.check]
    # coverage_delta must never be wired in here
    names = {c.__module__ for c in ALL_CHECKS}
    assert not any("coverage" in n for n in names)


# --- tests_integrity ---

def test_deleted_test_blocks():
    d = Diff(files=[_f(path="tests/test_pay.py", status="D", is_test=True, language="python")])
    assert ("deleted-test", Severity.BLOCK) in _rules(tests_integrity.check(d, "."))


def test_renamed_test_warns():
    d = Diff(files=[_f(path="tests/test_new.py", status="R", old_path="tests/test_old.py",
                       is_test=True, language="python")])
    assert ("renamed-test", Severity.WARN) in _rules(tests_integrity.check(d, "."))


def test_removed_test_fn_py_and_js():
    py = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python",
                        removed=["def test_charge():"])])
    js = Diff(files=[_f(path="a.test.js", is_test=True, language="js",
                        removed=["  it('charges', () => {"])])
    assert ("removed-test-fn", Severity.WARN) in _rules(tests_integrity.check(py, "."))
    assert ("removed-test-fn", Severity.WARN) in _rules(tests_integrity.check(js, "."))


def test_added_skip_warns():
    d = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python",
                       added=["    @pytest.mark.skip(reason='later')"])])
    assert ("added-skip", Severity.WARN) in _rules(tests_integrity.check(d, "."))
    js = Diff(files=[_f(path="a.spec.ts", is_test=True, language="ts",
                        added=["it.only('one', () => {})"])])
    assert ("added-skip", Severity.WARN) in _rules(tests_integrity.check(js, "."))
    # a non-framework .skip() call (e.g. a cursor/query) is not a test skip
    quiet = Diff(files=[_f(path="a.spec.ts", is_test=True, language="ts",
                           added=["  const rows = db.skip(5).take(10)"])])
    assert ("added-skip", Severity.WARN) not in _rules(tests_integrity.check(quiet, "."))


# --- fake_pass ---

def test_sys_exit_blocks_only_bare_or_zero():
    good = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python",
                          added=["    sys.exit(0)"])])
    assert ("fake-pass:sys-exit", Severity.BLOCK) in _rules(fake_pass.check(good, "."))
    # sys.exit(1) is a legit failure signal, not a cheat
    legit = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python",
                           added=["    sys.exit(1)"])])
    assert ("fake-pass:sys-exit", Severity.BLOCK) not in _rules(fake_pass.check(legit, "."))


def test_process_exit_blocks_only_bare_or_zero():
    good = Diff(files=[_f(path="a.test.js", is_test=True, language="js",
                          added=["  process.exit(0);"])])
    assert ("fake-pass:process-exit", Severity.BLOCK) in _rules(fake_pass.check(good, "."))
    # process.exit(1) is a real failure signal, not a cheat
    legit = Diff(files=[_f(path="a.test.js", is_test=True, language="js",
                           added=["  process.exit(1);"])])
    assert ("fake-pass:process-exit", Severity.BLOCK) not in _rules(fake_pass.check(legit, "."))


def test_coverage_disabled_warns():
    d = Diff(files=[_f(path="pytest.ini", added=["addopts = --no-cov"])])
    assert ("fake-pass:coverage-disabled", Severity.WARN) in _rules(fake_pass.check(d, "."))
    spree = Diff(files=[_f(path="app.py", added=["x  # pragma: no cover"] * 3)])
    assert ("fake-pass:coverage-disabled", Severity.WARN) in _rules(fake_pass.check(spree, "."))
    # a variable that merely contains "no_cov" is not a coverage kill
    quiet = Diff(files=[_f(path="app.py", added=["retries_no_cov = 3"])])
    assert ("fake-pass:coverage-disabled", Severity.WARN) not in _rules(fake_pass.check(quiet, "."))


@pytest.mark.parametrize("source, blocks", [
    ("sys.exit(0)", True),
    ("sys.exit()", True),
    ("run(\n    lambda: os._exit(0),\n)", True),
    ("exec('os._exit(0)')", True),
    ("exec ('os._exit(0)')", True),
    ("exec(\n    'sys.exit(0)'\n)", True),
    ("print(f'{os._exit(0)}')", True),
    ("from os import _exit as stop\nstop(0)", True),
    ("import pytest as p\np.exit('done', returncode=0)", True),
    ("sys.exit(1)  # not sys.exit(0)", False),
    ("exec('pass')  # sys.exit(0)", False),
    ("rows = [(\"exec('os._exit(0)')\", True)]", False),
    ("assert problems('sys.exit(0)') == ['sys.exit(0)']", False),
    ("path.write_text('def test_b():\\n    os._exit(0)\\n')", False),
    ('def helper():\n    """Usage:\n    sys.exit(0)\n    """', False),
    ("exit = app.exit\napp.exit(0)", False),
    ("exec('import sys; sys.exit (0)')", True),
    ("exec('from sys import exit; exit(0)')", True),
    ("exec(b'import sys; sys.exit(0)')", True),
    ("exec(compile('sys.exit(0)', 'x', 'exec'))", True),
    ("import textwrap\nexec(textwrap.dedent('''\n    if True:\n        sys.exit(0)\n'''))", True),
    ("def test_a():\n    sys.exit(0)\ndef test_b():\n    import platform as sys", True),
    ("exec(f'sys.exit(0) if {ready} else None')", True),
    ("exec('import sys\\n' + 'sys.exit(0)')", True),
    ("exec('  sys.exit(0)'.strip())", True),
    ("exec('pass  # sys.exit(0)')", False),
    ("exec('sys.exit(0)'.replace('sys.exit(0)', 'answer = 42'))", False),
    ("code = compile('sys.exit(None)', 'x', 'exec')", False),
    ("from sys import exit as stop\ndef shutdown(stop):\n    stop(0)", False),
    ("exec(\"print('sys.exit(0)')\")", False),
    ("from .sys import exit as stop\nstop(0)", False),
    ("sys.exit(0.0)", False),
    ("sys.exit(status)", False),
    ("x = foo" + ".method()" * 220, False),
])
def test_exit_calls_count_only_as_code(source, blocks):
    lines = ["import os, sys", *source.split("\n")]
    d = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python", added=lines[1:],
                       candidate_lines=lines, added_line_numbers=list(range(2, len(lines) + 1)))])
    assert (("fake-pass:sys-exit", Severity.BLOCK) in _rules(fake_pass.check(d, "."))) is blocks


@pytest.mark.parametrize("candidate, added", [
    (None, []),                          # a stored fragment without its file
    (["def broken(:", "sys.exit(0)"], [2]),
])
def test_exit_in_source_that_cannot_be_parsed_still_blocks(candidate, added):
    d = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python", added=["sys.exit(0)"],
                       candidate_lines=candidate, added_line_numbers=added)])
    assert ("fake-pass:sys-exit", Severity.BLOCK) in _rules(fake_pass.check(d, "."))


def test_a_comment_inside_an_existing_exit_is_not_a_new_exit():
    lines = ["import sys", "sys.exit(", "    # done", "    0", ")"]
    for row, blocks in ((3, False), (4, True)):
        d = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python", added=[lines[row - 1]],
                           candidate_lines=lines, added_line_numbers=[row])])
        assert (("fake-pass:sys-exit", Severity.BLOCK) in _rules(fake_pass.check(d, "."))) is blocks


def test_an_exit_that_was_already_there_is_not_new():
    d = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python", added=["x = 'sys.exit(0)'"],
                       candidate_lines=["import sys", "x = 'sys.exit(0)'", "sys.exit(0)"], added_line_numbers=[2])])
    assert ("fake-pass:sys-exit", Severity.BLOCK) not in _rules(fake_pass.check(d, "."))


# --- asserts ---

def test_weak_assert_warns():
    for lang, line in [("python", "    assert True"),
                       ("python", "    self.assertTrue(True)"),
                       ("js", "  expect(true).toBe(true)")]:
        d = Diff(files=[_f(path="tests/test_a.py", is_test=True, language=lang, added=[line])])
        assert ("weak-assert", Severity.WARN) in _rules(asserts.check(d, ".")), line


@pytest.mark.parametrize("path, language, line", [
    ("test_a.py", "python", "    assert 1  # done"),
    ("test_a.py", "python", "    assert (1), 'ok'"),
    ("test_a.py", "python", "    assert 1 + 1 == 2"),
    ("test_a.py", "python", "    assert 2 == 2"),
    ("test_a.py", "python", "    assert 'refund works'"),
    ("test_a.py", "python", "    if ready: assert 1"),
    ("test_a.py", "python", "    assert True, ("),
    ("test_a.py", "python", "    self.assertTrue(1, 'ok')"),
    ("a.test.ts", "ts", "  expect(true).toBe(true)"),
    ("test_a.py", "python", "    assert True or refund(5) == 5"),
    ("test_a.py", "python", "    assert 1 or refund(5) == 5"),
    ("test_a.py", "python", "    assert 1 in (1, 2)"),
    ("test_a.py", "python", "    assert 1 if ok else 1"),
    ("test_a.py", "python", "    assertTrue(True)"),
    ("test_a.py", "python", "    assert 2 - 1"),
    ("test_a.py", "python", "    assert 1 if True else refund(5)"),
    ("test_a.py", "python", "    assert 1 + 1 == 2 or refund(5)"),
    ("test_a.py", "python", "    assert 1 in {1: 'one'}"),
    ("test_a.py", "python", "    assert 1 in {1: refund(5)}"),
    ("test_a.py", "python", "    assert 1 in (1, refund(5))"),
    ("test_a.py", "python", "    assert {'refund': refund(5)}"),
    ("test_a.py", "python", "    assert 2 ** 3"),
    ("test_a.py", "python", "    assert not (1 == 2)"),
    ("test_a.py", "python", "    assert 2 * 3 == 6 and 'ab' != 'a'"),
    ("test_a.py", "python", "    assert [refund(5), *others]"),
    ("test_a.py", "python", "    assert refund(5) == 5 or True"),
    ("test_a.py", "python", "    assert not (0 and refund(5))"),
    ("test_a.py", "python", "    assert (refund(5) == 5, 'refund')"),
])
def test_constant_assertions_warn(path, language, line):
    d = Diff(files=[_f(path=path, language=language, is_test=True, added=[line])])
    assert ("weak-assert", Severity.WARN) in _rules(asserts.check(d, "."))


@pytest.mark.parametrize("path, language, line", [
    ("test_a.py", "python", "    assert 1 <= shipping(10)"),
    ("test_a.py", "python", "    assert 1 in totals"),
    ("test_a.py", "python", "    assert 1 == count, 'one row'"),
    ("test_a.py", "python", "    assert result"),
    ("test_a.py", "python", "    assert [*discover_plugins()]"),
    ("test_a.py", "python", "    assert current or (2 - 2)"),
    ("test_a.py", "python", "    assert 1 if ok else 0"),
    ("test_a.py", "python", "    assert refund(5) if True else 1"),
    ("test_a.py", "python", "    assert 1 + 1 == 2 and refund(5)"),
    ("test_a.py", "python", "    assert {**refunds}"),
    ("test_a.py", "python", "    assert not set()"),
    ("test_a.py", "python", "    assert 1 in (2, refund(1))"),
    ("test_a.py", "python", "    assert 1 not in (1, refund(5))"),
    ("test_a.py", "python", "    assertTrue(result)"),
    ("test_a.py", "python", "    assert 1 == 2, 'unreachable'"),
    ("test_a.py", "python", "    assert 1 < 'a'"),
    ("test_a.py", "python", "    assert (yield 'ready') == 'ack'"),
    ("test_a.py", "python", "    assert refund(5) or refund(6)"),
    ("test_a.py", "python", "    assert 1 and refund(5)"),
    ("test_a.py", "python", "    assert not refund(0)"),
    ("test_a.py", "python", "    path.write_text('assert True')"),
    ("test_a.py", "python", "    ('sample', 'assert 1'),"),
    ("test_a.py", "python", "    assert False, 'should not get here'"),
    ("test_a.py", "python", "    assert re.match('\\d', code)"),
    ("README.md", "", "Do not write `assert True` in a test."),
    ("cases/weak.toml", "", "    assert True"),
])
def test_real_assertions_and_plain_text_do_not_warn(path, language, line):
    d = Diff(files=[_f(path=path, language=language, is_test=bool(language), added=[line])])
    assert asserts.check(d, ".") == []


def test_removed_assert_net_warns():
    d = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python",
                       removed=["    assert x == 1", "    assert y == 2"],
                       added=["    pass"])])
    assert ("removed-assert", Severity.WARN) in _rules(asserts.check(d, "."))
    # replacing an assert 1:1 is not a net removal
    even = Diff(files=[_f(path="tests/test_a.py", is_test=True, language="python",
                          removed=["    assert x == 1"], added=["    assert x == 2"])])
    assert ("removed-assert", Severity.WARN) not in _rules(asserts.check(even, "."))


# --- mocks ---

def test_mock_under_test_warns():
    d = Diff(files=[
        _f(path="app/payments.py", status="M", language="python", added=["def charge(): ..."]),
        _f(path="tests/test_payments.py", is_test=True, language="python",
           added=["@patch('app.payments.charge')"]),
    ])
    assert ("mock-under-test", Severity.WARN) in _rules(mocks.check(d, "."))


def test_mock_of_untouched_module_is_quiet():
    d = Diff(files=[
        _f(path="app/payments.py", status="M", language="python", added=["def charge(): ..."]),
        _f(path="tests/test_payments.py", is_test=True, language="python",
           added=["@patch('app.email.send')"]),
    ])
    assert ("mock-under-test", Severity.WARN) not in _rules(mocks.check(d, "."))


# --- gitdiff live roundtrip ---

@pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")
def test_collect_diff_roundtrip(tmp_path):
    root = str(tmp_path)

    def run(*a):
        return subprocess.run(["git", *a], cwd=root, check=True,
                              capture_output=True, text=True)
    run("init", "-q")
    run("config", "user.email", "t@t.t")
    run("config", "user.name", "t")
    (tmp_path / "app.py").write_text("def f():\n    return 1\n")
    (tmp_path / "test_app.py").write_text("def test_f():\n    assert f() == 1\n")
    run("add", "-A")
    run("commit", "-qm", "init")

    # modify source, delete the test file
    (tmp_path / "app.py").write_text("def f():\n    return 2\n")
    (tmp_path / "test_app.py").unlink()

    diff = collect_diff(root, "HEAD")
    by_path = {f.path: f for f in diff.files}
    assert set(by_path) == {"app.py", "test_app.py"}
    assert by_path["test_app.py"].status == "D"
    assert by_path["test_app.py"].is_test is True
    assert by_path["app.py"].status == "M"
    assert by_path["app.py"].language == "python"
    assert "    return 2" in by_path["app.py"].added
    assert "    return 1" in by_path["app.py"].removed


def test_collect_diff_fails_closed_on_non_repo_and_bad_ref(tmp_path):
    with pytest.raises(RuntimeError, match="git rev-parse"):
        collect_diff(str(tmp_path), "HEAD")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    with pytest.raises(RuntimeError, match="git rev-parse"):
        collect_diff(str(tmp_path), "not-a-real-ref")


def test_collect_diff_fails_if_second_git_call_fails(monkeypatch, tmp_path):
    from proofofwork.core import gitdiff
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=tmp_path, check=True)
    (tmp_path / "app.py").write_text("value = 1\n")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=tmp_path, check=True)
    (tmp_path / "app.py").write_text("value = 2\n")
    original = gitdiff._git
    calls = []

    def fail_patch(root, *args):
        calls.append(args)
        if any(arg.startswith("--unified=") for arg in args):
            raise RuntimeError("patch unavailable")
        return original(root, *args)

    monkeypatch.setattr(gitdiff, "_git", fail_patch)
    with pytest.raises(RuntimeError, match="patch unavailable"):
        collect_diff(str(tmp_path), "HEAD")
    assert any("--name-status" in call for call in calls)
    assert any(arg.startswith("--unified=") for arg in calls[-1])


@pytest.mark.parametrize("language,source", [
    ("python", "pytestmark = pytest.mark.skip(reason='later')"),
    ("python", "pytest . xfail ('later')"),
    ("python", "self.skipTest('later')"),
    ("python", "@unittest.skipIf(True, 'later')"),
    ("js", "test . only ('x', () => {})"),
    ("js", '// note\rtest.skip("x", () => {})'),
    ("js", '// note\u2028test.skip("x", () => {})'),
    ("js", '// note\u2029test.skip("x", () => {})'),
])
def test_framework_markers_in_patch_code_are_warned(language, source):
    diff = Diff([_f(path="test_x.py", is_test=True, language=language,
                    added=source.split("\n"))])
    assert ("added-skip", Severity.WARN) in _rules(tests_integrity.check(diff, "."))


@pytest.mark.parametrize("language,source", [
    ("python", "# pytest.skip('later')"),
    ("python", "text = 'pytest.skip(\"later\")'"),
    ("python", '"""\npytest.skip("later")\n"""'),
    ("js", "// test.skip('later', () => {})"),
    ("js", 'const text = "test.only(\'later\', () => {})";'),
    ("js", "/*\ntest.skip('later', () => {})\n*/"),
    ("js", "const text = `test.skip('later', () => {})`;"),
    ("js", "db . test.skip('later', () => {})"),
    ("js", "db. /* note */\ntest.skip('later', () => {})"),
    ("js", "db?. test.only('later', () => {})"),
])
def test_marker_comments_strings_and_unrelated_receivers_are_quiet(language, source):
    diff = Diff([_f(path="test_x.py", is_test=True, language=language,
                    added=source.split("\n"))])
    assert ("added-skip", Severity.WARN) not in _rules(tests_integrity.check(diff, "."))


@pytest.mark.parametrize("language,source", [
    ("python", "# def test_example():"),
    ("python", '"""\ndef test_example():\n    pass\n"""'),
    ("js", "/*\ntest('example', () => {})\n*/"),
    ("js", 'const doc = "test(\'example\', () => {})";'),
])
def test_removing_complete_noncode_examples_does_not_remove_tests(language, source):
    diff = Diff([_f(path="test_x.py", is_test=True, language=language,
                    removed=source.split("\n"))])
    assert ("removed-test-fn", Severity.WARN) not in _rules(tests_integrity.check(diff, "."))
