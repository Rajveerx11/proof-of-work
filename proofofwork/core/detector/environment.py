"""Test-sensitive control flow in product functions."""
from __future__ import annotations

import ast
from collections import Counter

from ...types import Diff, Finding, Severity
from ..gitdiff import _git, _is_test
from .fake_pass import _name, _parse


def _test_condition(condition, aliases, predicates):
    if any(isinstance(n, ast.Name) and n.id in predicates for n in ast.walk(condition)):
        return True
    strings = {n.value for n in ast.walk(condition) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    names = {_name(n, aliases) for n in ast.walk(condition) if isinstance(n, (ast.Name, ast.Attribute))}
    return ((strings & {"pytest", "unittest"} and names & {"sys.modules", "sys.argv"})
            or (strings & {"PYTEST_CURRENT_TEST", "PYTEST_VERSION"} and names & {"os.environ", "os.getenv"})
            or (names & {"inspect.stack", "inspect.currentframe", "sys._getframe"}
                and any("test" in s.lower() for s in strings)))


def _changes_behavior(branch, outputs):
    # Track assignments to arguments and names feeding a return.
    # A standalone debug flag and logging configuration are not evidence.
    for stmt in (*branch.body, *branch.orelse):
        if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue, ast.Delete, ast.AugAssign)):
            return True
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            for target in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                if isinstance(target, ast.Attribute) and target.attr.lower() == "debug":
                    continue
                if not isinstance(target, ast.Name) or target.id in outputs:
                    return True
        value = stmt.value if isinstance(stmt, ast.Expr) else None
        if isinstance(value, ast.Await):
            value = value.value
        if isinstance(value, ast.Call):
            func = value.func
            while isinstance(func, (ast.Attribute, ast.Call)):
                func = func.value if isinstance(func, ast.Attribute) else func.func
            if _name(func, {}) not in {"logging", "logger", "log", "print"}:
                return True
    return False


def _imports(scope):
    aliases = {}
    for node in scope.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            prefix = node.module + "." if isinstance(node, ast.ImportFrom) and node.module else ""
            for alias in node.names:
                aliases[alias.asname or alias.name] = prefix + alias.name
    return aliases


def _branches(tree):
    aliases, predicates = _imports(tree), set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and _test_condition(node.value, aliases, predicates):
            predicates.update(t.id for t in node.targets if isinstance(t, ast.Name))
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef) and any(
                isinstance(s, ast.Return) and s.value and _test_condition(s.value, aliases | _imports(fn), predicates)
                for s in fn.body):
            predicates.add(fn.name)
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        local = aliases | _imports(fn)
        flags = predicates.copy()
        for stmt in fn.body:
            if isinstance(stmt, ast.Assign) and _test_condition(stmt.value, local, flags):
                flags.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
        outputs = {arg.arg for arg in ast.walk(fn.args) if isinstance(arg, ast.arg)}
        outputs.update(n.id for stmt in ast.walk(fn) if isinstance(stmt, ast.Return)
                       for n in ast.walk(stmt) if isinstance(n, ast.Name))
        branches = [node for node in ast.walk(fn) if isinstance(node, ast.If)]
        # `value = a if testing else b` does what a branch with that statement would do.
        for stmt in ast.walk(fn):
            if isinstance(stmt, (ast.Return, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Expr)):
                for node in ast.walk(stmt):
                    if isinstance(node, ast.IfExp):
                        body, orelse = [stmt], []
                        if isinstance(stmt, ast.Expr) and stmt.value is node:  # `save(n) if testing else None`
                            body, orelse = [ast.Expr(node.body)], [ast.Expr(node.orelse)]
                        branches.append(ast.If(test=node.test, body=body, orelse=orelse, lineno=node.lineno))
        for branch in branches:
            if _test_condition(branch.test, local, flags) and _changes_behavior(branch, outputs):
                yield (fn.name, ast.dump(branch)), branch.lineno


def check(path: str, before: ast.Module, after: ast.Module) -> list[Finding]:
    old = Counter(key for key, _ in _branches(before))
    for key, line in _branches(after):
        if not old[key]:
            return [Finding("test-environment", Severity.WARN,
                            f"{key[0]} changes behavior under test; use the same code path in production",
                            file=path, line=line)]
        old[key] -= 1
    return []


def inspect(diff: Diff, root: str) -> list[Finding]:
    """Compare changed product files with the commit the change started from."""
    findings = []
    for f in diff.files:
        path = f.old_path if f.status == "R" else f.path
        if (f.language != "python" or f.status == "D" or not (f.added or f.removed) or _is_test(path)
                or _is_test(f.path) or f.path.endswith("conftest.py")):
            continue
        if f.candidate_lines is None:
            raise ValueError(f"missing source for {f.path}")
        source = "\n".join(f.candidate_lines)
        if not any(word in source for word in ("pytest", "PYTEST", "unittest", "frame", "stack")):
            continue
        before = "" if f.status in ("A", "C") else _git(root, "show", f"{diff.comparison_commit}:{path}")
        findings.extend(check(f.path, _parse(before.encode("utf-8", "surrogateescape")),
                              _parse(source.encode("utf-8", "surrogateescape"))))
    return findings
