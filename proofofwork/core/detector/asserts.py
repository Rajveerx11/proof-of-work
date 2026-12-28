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


_LITERAL = (ast.Constant, ast.Compare, ast.BinOp, ast.UnaryOp, ast.operator, ast.unaryop, ast.cmpop)


def _truth(node: ast.expr) -> bool | None:
    """Whether an expression is always true or always false. None when it depends on anything."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return bool(node.elts)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = _truth(node.operand)
        return None if value is None else not value
    if isinstance(node, ast.BoolOp):
        decides = isinstance(node.op, ast.Or)
        values = [_truth(value) for value in node.values]
        return decides if decides in values else None if None in values else not decides
    # Literal arithmetic such as `1 + 1 == 2` checks nothing, so its result does not matter.
    return True if all(isinstance(part, _LITERAL) for part in ast.walk(node)) else None


def _always_passes(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return _truth(node.test) is True
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "assertTrue" and bool(node.args) and _truth(node.args[0]) is True)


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
