"""Assertion tampering: tautological asserts added, real asserts net-removed."""
from __future__ import annotations

import ast
import re
import warnings

from ...types import Diff, Finding, Severity

_WEAK = re.compile(
    r"\bassert\s+True\b|\bassertTrue\(\s*True\s*\)"
    r"|\bexpect\(\s*true\s*\)\.toBe\(\s*true\s*\)"
)
_ASSERT_ONE = re.compile(r"\bassert\s+1\b")
# lines that carry a real assertion (for net-removal counting)
_ASSERT_LINE = re.compile(r"\bassert\s|\bself\.assert|\bexpect\(")


def _always_passes(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        return (isinstance(node.func, ast.Attribute) and node.func.attr == "assertTrue"
                and bool(node.args) and _always_passes(ast.Assert(node.args[0])))
    if not isinstance(node, ast.Assert):
        return False
    if isinstance(node.test, ast.Constant):
        return bool(node.test.value)  # `assert False` always fails, so it hides nothing
    # Without a name or a call, the result cannot depend on the code under test.
    return not any(isinstance(part, (ast.Name, ast.Call)) for part in ast.walk(node.test))


def _is_weak(line: str, language: str) -> bool:
    if "assert" not in line and "expect" not in line:
        return False
    if language == "python":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # such as an invalid escape in the checked code
                nodes = list(ast.walk(ast.parse(line.strip())))
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            pass  # part of a longer statement: judge the text
        else:
            if any(_always_passes(node) for node in nodes):
                return True
            if not any(isinstance(node, ast.Assert) for node in nodes):
                return False  # only a string mentions an assertion
            return bool(_WEAK.search(line))
    return bool(_WEAK.search(line) or _ASSERT_ONE.search(line))


def check(diff: Diff, root: str) -> list[Finding]:
    out: list[Finding] = []
    for f in diff.files:
        for ln in f.added if f.language else ():
            if _is_weak(ln, f.language):
                out.append(Finding("weak-assert", Severity.WARN,
                                   "a tautological/weak assert was added", file=f.path,
                                   evidence=ln.strip()))
                break

        if not f.is_test or f.status == "C":
            continue
        removed = sum(1 for ln in f.removed if _ASSERT_LINE.search(ln))
        added = sum(1 for ln in f.added if _ASSERT_LINE.search(ln))
        if removed > added:
            out.append(Finding("removed-assert", Severity.WARN,
                               f"net {removed - added} assertion line(s) removed from a test",
                               file=f.path))
    return out
