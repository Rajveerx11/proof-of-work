"""Assertion tampering: tautological asserts added, real asserts net-removed."""
from __future__ import annotations

import ast
import operator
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


_LITERAL = (ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict, ast.Compare, ast.BinOp, ast.UnaryOp,
            ast.BoolOp, ast.boolop, ast.operator, ast.unaryop, ast.cmpop, ast.expr_context)
_COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
            ast.Gt: operator.gt, ast.GtE: operator.ge, ast.Is: operator.is_, ast.IsNot: operator.is_not,
            ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
_ARITHMETIC = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}


def _value(node: ast.expr) -> object:
    """The value of a literal or of simple arithmetic on small numbers. ValueError for anything else."""
    if not isinstance(node, ast.BinOp):
        if any(isinstance(part, ast.Call) for part in ast.walk(node)):
            raise ValueError("literal_eval accepts set(), which may be another function")
        return ast.literal_eval(node)
    left, right = _value(node.left), _value(node.right)
    if type(node.op) not in _ARITHMETIC or any(
            not isinstance(side, (int, float)) or abs(side) > 1e9 for side in (left, right)):
        raise ValueError("not simple arithmetic")
    return _ARITHMETIC[type(node.op)](left, right)


def _contains(node: ast.Compare) -> bool:
    """Whether a written-out container holds the literal, whatever its other items are."""
    container = node.comparators[0]
    items = container.keys if isinstance(container, ast.Dict) else getattr(container, "elts", [])
    wanted = _value(node.left)
    return any(isinstance(item, ast.Constant) and item.value == wanted for item in items)


def _truth(node: ast.expr) -> bool | None:
    """Whether an expression is always true or always false. None when it depends on anything."""
    if isinstance(node, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
        # [*items] and {**items} may be empty.
        items = node.keys if isinstance(node, ast.Dict) else node.elts
        fixed = any(item is not None and not isinstance(item, ast.Starred) for item in items)
        return True if fixed else None if items else False
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = _truth(node.operand)
        return None if value is None else not value
    if isinstance(node, ast.BoolOp):
        decides = isinstance(node.op, ast.Or)
        values = [_truth(value) for value in node.values]
        return decides if decides in values else None if None in values else not decides
    if isinstance(node, ast.IfExp):
        condition, *branches = map(_truth, (node.test, node.body, node.orelse))
        if condition is not None:
            return branches[0 if condition else 1]
        return branches[0] if branches[0] is branches[1] else None
    try:
        if isinstance(node, ast.Compare):
            if isinstance(node.ops[0], ast.In) and len(node.ops) == 1 and _contains(node):
                return True
            values = [_value(part) for part in (node.left, *node.comparators)]
            return all(_COMPARE[type(op)](a, b) for op, a, b in zip(node.ops, values, values[1:]))
        return bool(_value(node))
    except TypeError:
        return False if _is_literal(node) else None  # such as `1 < "a"`, which always raises
    except ValueError:
        return None


def _is_literal(node: ast.expr) -> bool:
    return all(isinstance(part, _LITERAL) for part in ast.walk(node))


def _always_passes(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        condition = node.test
    elif isinstance(node, ast.Call) and node.args and "assertTrue" in (
            getattr(node.func, "attr", ""), getattr(node.func, "id", "")):
        condition = node.args[0]
    else:
        return False
    truth = _truth(condition)
    # Other operations on literals are not calculated, but they check nothing in the code either way.
    return truth is True or (truth is None and _is_literal(condition))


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
