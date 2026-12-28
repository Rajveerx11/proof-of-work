"""A preserved replay permits a structural match, never a blanket waiver."""
from __future__ import annotations

import ast
import builtins
import copy
import math
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, replace
from functools import lru_cache

from ...types import Diff, Finding, Severity
from ..gitdiff import _git, _is_test
from .asserts import _always_passes
from .fake_pass import _name, _parse
from .tests_integrity import _PY_CALLS, _PY_MARKS

_REMOVALS = {"removed-assert", "removed-test-fn"}


def inspect(diff: Diff, root: str, nodes=()):
    """Read both versions of each changed test file before the candidate runs. An exact rename has no patch hunk.

    With pytest's node IDs, read the files that only the project's own settings make tests instead.
    """
    modules, files = {}, None
    collected = {node.split("::")[0] for node in nodes}
    for f in diff.files:
        if f.language != "python" or f.status == "D" or not (f.added or f.removed or f.status == "R"):
            continue
        path = f.old_path if f.status == "R" else f.path
        default = _is_test(path) or _is_test(f.path) or f.path.endswith("conftest.py")
        if default if nodes else not default:
            continue
        if nodes and not collected & {path, f.path}:
            continue
        if f.candidate_lines is None and (f.added or f.removed):
            raise ValueError(f"missing source for {f.path}")
        old = "" if f.status in ("A", "C") else _git(root, "show", f"{diff.comparison_commit}:{path}")
        new = "\n".join(f.candidate_lines) if f.candidate_lines is not None else old
        try:
            before = _parse(old.encode("utf-8", "surrogateescape"))
        except SyntaxError:
            before = ast.Module(body=[], type_ignores=[])
        after = _parse(new.encode("utf-8", "surrogateescape"))
        if files is None:
            files = _module_names([*_git(root, "ls-tree", "-r", "-z", "--name-only", diff.comparison_commit).split("\0"),
                                   *(changed.path for changed in diff.files)])
        before.files = after.files = files
        modules[f.path] = path, before, after, old
    return modules


def _module_names(paths):
    """Every name that can import one of these files, from any folder: src/app/store.py gives app.store and store."""
    found = set()
    for path in paths:
        parts = path.removesuffix(".py").removesuffix("/__init__").split("/")
        for end in range(1, len(parts) + 1) if path.endswith(".py") else ():
            found |= {".".join(parts[start:end]) for start in range(end)}
    return frozenset(found)


def _items(expr, bindings):
    """Resolve literal iteration, including the usual dictionary views."""
    view = ""
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and not expr.args:
        view, expr = expr.func.attr, expr.func.value
    if isinstance(expr, ast.Name) and isinstance(table := bindings.get(expr.id), ast.Assign):
        expr = table.value
    if isinstance(expr, ast.Dict) and None not in expr.keys:
        if view == "items":
            return [ast.Tuple(elts=[k, v], ctx=ast.Load()) for k, v in zip(expr.keys, expr.values)]
        if view in ("", "keys", "values"):
            return expr.values if view == "values" else expr.keys
    if not view and isinstance(expr, (ast.Tuple, ast.List)):
        return expr.elts
    return None


def _rows(fn, bindings):
    for mark in fn.decorator_list:
        if (not isinstance(mark, ast.Call) or _name(mark.func, {}) != "pytest.mark.parametrize"
                or len(mark.args) != 2 or any(k.arg != "ids" for k in mark.keywords)):
            continue
        names, rows = mark.args
        if isinstance(names, ast.Constant) and isinstance(names.value, str):
            names = [s.strip() for s in names.value.split(",")]
        elif isinstance(names, (ast.Tuple, ast.List)):
            names = [getattr(s, "value", None) for s in names.elts]
        else:
            continue
        for row in _items(rows, bindings) or ():
            if isinstance(row, ast.Call) and _name(row.func, {}) == "pytest.param":
                if any(k.arg != "id" for k in row.keywords):
                    continue
                values = row.args
            elif len(names) > 1 and isinstance(row, (ast.Tuple, ast.List)):
                values = row.elts
            else:
                values = [row]
            yield dict(zip(names, values))


def _bindings(tree):
    """Index only top-level definitions. Ambiguous definitions have no usable identity."""
    result = {}

    def bind(name, value):
        result[name] = None if name in result else value

    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bind(alias.asname or alias.name.split(".")[0],
                     (getattr(node, "level", 0), getattr(node, "module", None), alias.name))
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)):
            bind(node.name, node)
        else:
            for name in ast.walk(node):
                if isinstance(name, ast.Name) and isinstance(name.ctx, (ast.Store, ast.Del)):
                    bind(name.id, node if isinstance(node, (ast.Assign, ast.AnnAssign)) else None)
            if isinstance(node, (ast.If, ast.Try, ast.With)):  # an import or definition in there depends on all of it
                for name in {a.asname or a.name.split(".")[0] for n in ast.walk(node)
                             if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names} | {
                                 n.name for n in ast.walk(node) if isinstance(n, (ast.FunctionDef, ast.ClassDef))}:
                    bind(name, node)
    return result


def _classes(cls, bindings):
    """A class and its base classes in the same file, nearest first."""
    found = [cls]
    for current in found:
        bases = [bindings.get(_name(base, {})) for base in current.bases]
        found.extend(base for base in bases if isinstance(base, ast.ClassDef) and base not in found)
    return found


def _tests(tree):
    """Every function that can be a test. The project's settings decide, so callers look it up in pytest's outcomes."""
    bindings = _bindings(tree)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node, None
        if isinstance(node, ast.ClassDef):
            seen = set()  # a class runs the tests it inherits under its own name
            for current in _classes(node, bindings):
                methods = [m for m in current.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
                yield from ((f"{node.name}::{m.name}", m, node) for m in methods if m.name not in seen)
                seen |= _bindings(current).keys()


def _reads(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}


def _dependencies(body, bindings, args=()):
    """Follow referenced definitions transitively, including fixture parameters."""
    pending = list(body)
    seen = {}
    while pending:
        node = pending.pop()
        names = _reads(node)
        if isinstance(node, ast.FunctionDef):
            names.update(a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs))
        for name in (names & bindings.keys()) - seen.keys() - set(args):
            value = bindings[name]
            if value is None:
                return None
            seen[name] = ast.dump(value) if isinstance(value, ast.AST) else value
            if isinstance(value, ast.AST):
                pending.append(value)
    return frozenset(seen.items())


def _calls(fn, bindings):
    """The names a test calls, itself or in the helpers and fixtures of its module that it uses."""
    pending, calls = [fn], set()
    for node in pending:
        names = {arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)}
        for stmt in node.body:
            # A helper runs when something calls it or gets it as an argument. `unused = parse` does nothing.
            for call in (n for n in ast.walk(stmt) if isinstance(n, ast.Call)):
                names |= _reads(call)
            calls |= {getattr(n.func, "attr", getattr(n.func, "id", "")) for n in ast.walk(stmt) if isinstance(n, ast.Call)}
            if isinstance(stmt, (ast.Return, ast.Raise)):
                break
        helpers = {name: found for name in names
                   if isinstance(found := bindings.get(name), (ast.FunctionDef, ast.AsyncFunctionDef))}
        calls -= helpers.keys()  # what a helper does counts, not that there is one
        pending += [helper for helper in helpers.values() if helper not in pending]
    return calls, {helper.name: helper for helper in pending[1:]}


def _work(helper, bindings):
    """What a helper runs or takes from an import, so that `return refund(x)` differs from `return 7`."""
    imported = {name for name in _reads(helper) if isinstance(bindings.get(name), tuple)}
    return _calls(helper, bindings)[0] | imported


class _Substitute(ast.NodeTransformer):
    def __init__(self, bindings):
        self.bindings = bindings

    def visit_Name(self, node):
        return self.bindings.get(node.id, node) if isinstance(node.ctx, ast.Load) else node


def _call(stmt):
    return stmt.value if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) else None


def _mock_check(node):
    return isinstance(node, ast.Call) and getattr(node.func, "attr", "").startswith("assert_")


def _loop(stmt, bindings):
    """The names each round of a loop binds, or None when they are not plain names for listed items."""
    items = _items(stmt.iter, bindings) if isinstance(stmt, ast.For) else None
    if items is None:
        return None
    several = isinstance(stmt.target, ast.Tuple)
    targets = stmt.target.elts if several else [stmt.target]
    rounds = []
    for item in items:
        parts = getattr(item, "elts", None) if several else [item]
        if (parts is None or len(parts) != len(targets) or any(isinstance(part, ast.Starred) for part in parts)
                or not all(isinstance(target, ast.Name) for target in targets)):
            return None
        rounds.append({target.id: part for target, part in zip(targets, parts)})
    return rounds


# Methods whose first word asks something. Any other method may change its object, also when a test checks its result.
_QUESTIONS = """all any as average balance can compute calculate contains copy count decode describe encode endswith equals
    exists find first format get has index is isoformat items join json keys last len length list lookup lower matches max mean
    min name peek price render repr search size split startswith state status str strftime strip sum summary text title to total
    upper value values"""


def _asks(method):
    return re.split(r"_|(?<=[a-z])(?=[A-Z])", method.strip("_"))[0].lower() in _QUESTIONS.split()


class _Setup(tuple):
    """The steps before a check. Some were calls on its object that repeat the check's own or can change the object;
    `changed` adds plain statements about that object, which `_key` compares for a test that moved."""

    def __new__(cls, steps, repeated, changed):
        self = super().__new__(cls, steps)
        self.repeated, self.changed = repeated, changed
        return self


def _within(steps, others):
    """Whether all steps happen in the others, in the same order and as often."""
    later = iter(others)
    return all(step in later for step in steps)


class _Moved(Counter):
    """The checks of the replacements, and what each one's object had been asked before."""

    def __init__(self, tests=()):
        super().__init__(key for test in tests for key in test.keys)
        self.repeated = {}
        for test in tests:
            for key, repeated in test.repeated():
                self.repeated.setdefault(key, []).append(repeated)

    def holds(self, key, count, repeated):
        return self[key] >= count and (not repeated or any(_within(repeated, found) for found in self.repeated.get(key, ())))


class _History(list):
    """Every step of a test before each check, with variables replaced by their values."""

    def __init__(self, values, files=frozenset()):
        self.files = files  # the project's modules
        self.values = 0
        # What each variable can share with others. A number or text has no state.
        self.objects = {name: set() for name, value in values.items() if isinstance(value, ast.Constant)}
        self.sources = {}  # the steps that each variable's value comes from
        self.results = frozenset()  # the variables that hold the result of a call

    def imported(self, node, bindings, called):
        """The object behind an imported name: app.store for app.store.items, Registry.cache for a class attribute."""
        root, _, rest = _name(node, {}).partition(".")
        match bindings.get(root):
            case (_, None, str(name)):
                path = root if name.split(".")[0] == root else name
                loaded = name
            case (_, str(module), str(name)):
                path, loaded = f"{module}.{name}", module
            case _:
                return None
        parts = (f"{path}.{rest}" if rest else path).split(".")
        if parts[0] in sys.stdlib_module_names | {"pytest"}:
            return None
        for end in range(1, len(parts) + 1):
            full = ".".join(parts[:end])
            if f"{loaded}.".startswith(f"{full}.") or full in self.files:
                continue  # a module
            if not parts[end - 1][:1].isupper() or parts[end - 1].isupper():  # Store is a class, STORE an object
                return "module", full
            if end == len(parts) and called:
                return "class", full
        return None

    def computed(self, node, bindings):
        """Whether some code gives the result of a call, also through a variable. {}, dict() and Cache() are plain values."""
        return any(isinstance(n, ast.Name) and n.id in self.results or isinstance(n, ast.Call) and not _is_pure(n, bindings)
                   and not re.match("[A-Z]", _name(n.func, {}).rpartition(".")[2]) for n in ast.walk(node))

    def shares(self, node, bindings):
        """The objects that some code uses, as a whole: cache for cache.keys. Calls can change those they are made on or
        get. Objects of the module or an import live on from test to test. Functions and classes are none."""
        nodes, found = list(ast.walk(node)), set()
        called = {id(n.func) for n in nodes if isinstance(n, ast.Call)}
        owners = {id(n.value) for n in nodes if isinstance(n, ast.Attribute)}
        compared = {id(side) for n in nodes if isinstance(n, ast.Compare)
                    and all(isinstance(op, ast.Eq | ast.NotEq | ast.Is | ast.IsNot) for op in n.ops)
                    for side in (n.left, *n.comparators)
                    if any(self.computed(other, bindings) for other in (n.left, *n.comparators) if other is not side)}
        for part in nodes:
            if not isinstance(part, ast.Name | ast.Attribute) or id(part) in owners:
                continue
            root = part
            while isinstance(root, ast.Attribute):
                root = root.value
            if not isinstance(root, ast.Name) or not isinstance(root.ctx, ast.Load):
                continue
            method = id(part) in called
            if root.id in self.objects:
                found |= self.objects[root.id]
            elif root.id not in bindings and not hasattr(builtins, root.id):
                found.add(root.id)
            elif method and part is root or id(part) in compared and getattr(part, "id", getattr(part, "attr", "")).isupper():
                continue  # a function by itself, or a constant that a result is compared with
            elif isinstance(bindings.get(root.id), ast.Assign | ast.AnnAssign):
                if not isinstance(bindings[root.id].value, ast.Constant):
                    found.add(("module", root.id))
            elif (full := self.imported(part.value if method else part, bindings, method)) is not None:
                found.add(full)
        return found

    def mark(self, stmt, bindings):
        """Note on each call which objects it uses itself, before variables are replaced by their values."""
        for call in ast.walk(stmt):
            if isinstance(call, ast.Call):
                call.objects = self.shares(call, bindings)

    def made(self, node, source):
        """The steps that produced a value in some code, such as x = f() before a check of x."""
        texts = {ast.dump(n) for n in ast.walk(node) if isinstance(n, ast.Call)}
        steps = set().union(*(self.sources.get(name, ()) for name in _reads(source)))
        return {step for step in steps if self[step][0] in texts}

    def bind(self, names, value, start, bindings):
        self.values += 1
        shared = set() if isinstance(value, ast.Constant) else self.shares(value, bindings) | {self.values}
        steps = set(range(start, len(self))).union(*(self.sources.get(name, ()) for name in _reads(value)))
        self.results = self.results | set(names) if self.computed(value, bindings) else self.results - set(names)
        self.objects |= dict.fromkeys(names, shared)
        self.sources |= dict.fromkeys(names, steps)

    def add(self, node, source, bindings):
        if isinstance(node, ast.Pass) or isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return
        plain = isinstance(node, ast.Assign | ast.AnnAssign) and all(
            isinstance(target, ast.Name) for target in getattr(node, "targets", None) or [node.target])
        if not plain and not isinstance(node, ast.Assert) and not _raises(node):
            calls = [call for call in ast.walk(node) if isinstance(call, ast.Call)]
            if not (isinstance(node, ast.Expr) and calls and all(_is_pure(call, bindings) for call in calls)):
                self.append((ast.dump(node), None, self.shares(source, bindings)))
            return
        known = {self[step][0] for step in self.made(node, source)}
        for call in ast.walk(node):  # a call for its result can change something too
            if isinstance(call, ast.Call) and not _is_pure(call, bindings) and (text := ast.dump(call)) not in known:
                self.append((text, getattr(call.func, "attr", None) or getattr(call.func, "id", ""),
                             getattr(call, "objects", set())))

    def before(self, check, source, bindings):
        # Calls of the function that a check is about do not lead to each other, unless they share an object.
        asked = {getattr(n, "attr", None) or getattr(n, "id", None) for n in ast.walk(check)} - {None}
        shared, made = self.shares(source, bindings), self.made(check, source)
        steps = []
        for step, (text, function, objects) in enumerate(self):
            common = objects & shared
            again = function in asked and any(not isinstance(name, tuple) for name in common)
            # User.parse(a) and User.parse(b) are independent; User.create(a) and User.count() may not be.
            state = any(name[0] != "class" or function not in asked for name in common if isinstance(name, tuple))
            change = function is not None and (state or any(not isinstance(name, tuple) for name in common)) and not _asks(function)
            if step not in made and (function not in asked or again or change):
                steps.append((text, again or change, function is None and common))
        return _Setup((text for text, _, _ in steps), tuple(text for text, again, _ in steps if again),
                      tuple(text for text, again, change in steps if again or change))


def _checks(body, bindings, values, *, inline=True, history=None):
    """Yield normalized checks alongside their original syntax and setup. Keep unsupported control flow opaque."""
    assignments = Counter()
    history = _History(values) if history is None else history
    for stmt in body:
        if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
            break
        if (rounds := _loop(stmt, bindings)) is not None:
            for row in rounds:
                for name, value in row.items():
                    history.objects[name] = set() if isinstance(value, ast.Constant) else history.shares(stmt.iter, bindings)
                yield from _checks(stmt.body, bindings, values | row, inline=inline, history=history)
            continue
        history.mark(stmt, bindings)
        node = _Substitute(values).visit(copy.deepcopy(stmt))
        if isinstance(node, ast.Assert):
            if _always_passes(stmt) or isinstance(node.test, ast.Name) and isinstance(
                    bindings.get(node.test.id), (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue  # a function or class is always true
            for test in _assertions(node.test):
                yield stmt, test, history.before(test, stmt, bindings)
                history.add(ast.Assert(test=test), stmt, bindings)
        elif _raises(node):
            yield stmt, node, history.before(node, stmt, bindings)
            history.add(node, stmt, bindings)
        elif _mock_check(call := _call(node)):
            yield stmt, call, history.before(call, stmt, bindings)
        elif inline and call and isinstance(helper := bindings.get(_name(call.func, {})), ast.FunctionDef):
            if not helper.decorator_list and not call.keywords and len(call.args) == len(helper.args.args):
                args = {a.arg: v for a, v in zip(helper.args.args, call.args)}
                outer = history.objects.copy(), history.sources.copy(), history.results
                for name, value in zip(args, stmt.value.args):
                    history.bind([name], value, len(history), bindings)
                yield from _checks(helper.body, bindings, args, inline=False, history=history)
                history.objects, history.sources, history.results = outer
            else:
                history.add(node, stmt, bindings)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            start = len(history)
            history.add(node, stmt, bindings)
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if stmt.value is not None:
                history.bind([t.id for t in targets if isinstance(t, ast.Name)], stmt.value, start, bindings)
            for t in targets:
                if isinstance(t, ast.Name) and node.value is not None:
                    if sum(1 for _ in ast.walk(node.value)) > 10000:
                        raise ValueError("expanded test expression too large; split the test and retry")
                    key = ast.dump(node.value)
                    assignments[key] += 1
                    # Separate repeated constructions, e.g. two independent Mock() receivers.
                    values[t.id] = (node.value if assignments[key] == 1 else
                                    ast.Name(id=f"<{key} #{assignments[key]}>", ctx=ast.Load()))
        elif any(isinstance(n, ast.Assert) or _raises(n) or _mock_check(n) for n in ast.walk(node)):
            yield stmt, node, history.before(node, stmt, bindings)
            history.add(node, stmt, bindings)
        else:
            history.add(node, stmt, bindings)


def _assertions(test):
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        for part in test.values:
            yield from _assertions(part)
    elif _equal(test) and isinstance(test.left, (ast.Tuple, ast.List)) and (
            type(test.left) is type(test.comparators[0]) and len(test.left.elts) == len(test.comparators[0].elts) > 1):
        for a, b in zip(test.left.elts, test.comparators[0].elts):
            yield ast.Compare(left=a, ops=[ast.Eq()], comparators=[b])
    else:
        yield test


def _equal(node):
    return isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)


def _raises(node):
    if isinstance(node, ast.With) and len(node.items) == 1:
        call = node.items[0].context_expr
        if isinstance(call, ast.Call) and _name(call.func, {}) == "pytest.raises" and call.args:
            return call


def _literal(node):
    try:
        ast.literal_eval(node)
        return True
    except (TypeError, ValueError):
        return False


def _narrows(old, new):
    """A plain text that the original pattern matches rejects everything the original rejected."""
    if ast.dump(old) == ast.dump(new):
        return True
    if not (isinstance(old, ast.Constant) and isinstance(new, ast.Constant)
            and isinstance(old.value, str) and isinstance(new.value, str)):
        return False
    (before, *old_ends), (after, *new_ends) = map(_anchors, (old.value, new.value))
    if any(a and not b for a, b in zip(old_ends, new_ends)) or re.search(r"\^|\$|\\[AbBZ]|\(\?", before):
        return False
    text = ""
    for part in re.findall(r"\\.|.", after, re.DOTALL):
        if part in set("^$*+?{}[]()|\\") or (len(part) == 2 and part[1].isalnum()):
            return False
        if part == "." and re.search(r"\\\w|\[", before):
            return False  # an unescaped dot also allows characters that a class in the original rejects
        text += "\0" if part == "." else part[-1]
    try:
        return bool(re.search((r"\A" if old_ends[0] else "") + f"(?:{before})" + (r"\Z" if old_ends[1] else ""), text))
    except re.error:
        return False


def _anchors(pattern):
    start, end = pattern.startswith("^"), bool(re.search(r"(?<!\\)(?:\\\\)*\$$", pattern))
    return pattern[start:len(pattern) - end], start, end


def _covers(old, new):
    if ast.dump(old) == ast.dump(new):
        return True
    if (a := _raises(old)) and (b := _raises(new)):
        if ast.dump(a.args[0]) != ast.dump(b.args[0]):
            return False
        before, after = (next((k.value for k in call.keywords if k.arg == "match"), None) for call in (a, b))
        if before and not (after and _narrows(before, after)):
            return False
        if list(map(ast.dump, old.body)) == list(map(ast.dump, new.body)):
            return True
        # Another invalid literal passed to the same scalar conversion.
        first, second = _call(old.body[0]), _call(new.body[0])
        return (len(old.body) == len(new.body) == 1 and first and second
                and _name(first.func, {}) == _name(second.func, {}) in {"int", "float", "complex"}
                and all(_literal(v) for v in first.args + second.args))
    if not _equal(new):
        return False
    left, right = new.left, new.comparators[0]
    value = old.left if _equal(old) else old
    expected = old.comparators[0] if _equal(old) else None
    if expected and ast.dump(value) == ast.dump(right) and ast.dump(expected) == ast.dump(left):
        return True
    if isinstance(right, ast.Call) and _name(right.func, {}) == "pytest.approx" and not right.keywords:
        return (isinstance(expected, ast.Constant) and isinstance(expected.value, float)
                and len(right.args) == 1 and isinstance(right.args[0], ast.Constant)
                and isinstance(right.args[0].value, float) and math.isclose(expected.value, right.args[0].value)
                and ast.dump(value) == ast.dump(left))
    if not _literal(right):
        return False
    while True:
        if ast.dump(value) == ast.dump(left):
            return True
        if not isinstance(value, ast.Subscript):
            return False
        value = value.value


def _key(args, body, bindings, source=None, check=None):
    """Pair the normalized check with its setup, including mutations of the receiver."""
    if source in body:
        needed, selected = _reads(source), [check]
        for stmt in reversed(body[:body.index(source)]):
            if isinstance(stmt, ast.Assert) or _raises(stmt) or _mock_check(_call(stmt)):
                continue
            writes = {n.id for n in ast.walk(stmt) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            reads = _reads(stmt)
            if needed & (writes or reads):
                selected.append(stmt)
                needed = (needed - writes) | reads
        args, body = [a for a in args if a in needed], selected[::-1]
    # Local fixture names may change, but their definitions and dependencies must agree.
    fixtures, replacements = [], {}
    for i, name in enumerate(args):
        fixture = bindings.get(name)
        if isinstance(fixture, ast.FunctionDef) and any(
                _name(d, {}) == "pytest.fixture" for d in fixture.decorator_list):
            normalized = copy.copy(fixture)
            normalized.name = ""
            deps = _dependencies([fixture], bindings)
            if deps is None:
                return None
            fixtures.append((ast.dump(normalized), deps))
            replacements[name] = ast.Name(id=f"<fixture {i}>", ctx=ast.Load())
        elif name in bindings:
            return None
        else:
            fixtures.append(name)
    locals_ = {t.id: i for i, stmt in enumerate(body) if isinstance(stmt, ast.Assign)
               for t in stmt.targets if isinstance(t, ast.Name)}
    tree = ast.Module(body=copy.deepcopy(body), type_ignores=[])
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and n.id in locals_:
            n.id = f"<local {locals_[n.id]}>"
    replacements.update({k: v.value for k, v in bindings.items() if isinstance(v, ast.Assign)
                         and isinstance(v.value, ast.Constant) and k not in args})
    body = _Substitute(replacements).visit(tree).body
    deps = _dependencies(body, bindings, args)
    if deps is not None:
        return tuple(fixtures), tuple(map(ast.dump, body)), deps


class _Unittest(ast.NodeTransformer):
    """Translate the simple TestCase idiom to a local variable and pytest assertions."""

    def visit_Attribute(self, node):
        if isinstance(node.value, ast.Name) and node.value.id == "self":
            if node.attr == "assertRaises":
                return ast.Attribute(value=ast.Name(id="pytest", ctx=ast.Load()), attr="raises", ctx=ast.Load())
            return ast.Name(id=node.attr, ctx=node.ctx)
        return self.generic_visit(node)

    def visit_Expr(self, node):
        call = node.value
        if (isinstance(call, ast.Call) and _name(call.func, {}) == "self.assertEqual"
                and len(call.args) == 2 and not call.keywords):
            a, b = map(self.visit, call.args)
            return ast.Assert(test=ast.Compare(left=a, ops=[ast.Eq()], comparators=[b]), msg=None)
        return self.generic_visit(node)


def _platform_only(tree, path, passed):
    markers = [node for node in ast.walk(tree) if isinstance(node, ast.Attribute)
               and _name(node, {}) in _PY_MARKS | _PY_CALLS]
    if len(markers) != 1 or _name(markers[0], {}) != "pytest.mark.skipif":
        return False
    for name, fn, cls in _tests(tree):
        if cls or f"{path}::{name}" not in passed:
            continue
        for mark in fn.decorator_list:
            if not isinstance(mark, ast.Call) or mark.func is not markers[0]:
                continue
            match mark.args:
                case [ast.Compare(left=left, ops=[op], comparators=[ast.Constant(value=str(target))])]:
                    platform = {"sys.platform": sys.platform, "os.name": os.name}.get(_name(left, {}))
                    return platform is not None and ((isinstance(op, ast.Eq) and platform != target)
                                                     or (isinstance(op, ast.NotEq) and platform == target))
    return False


@dataclass
class _Test:
    checks: list
    rows: Counter
    items: Counter
    keys: tuple
    calls: set
    helpers: dict
    active: Counter
    acting: frozenset
    own: frozenset
    names: frozenset

    def repeated(self):
        if len(self.keys) != len(self.checks):
            return []
        return [(key, setup.repeated) for key, (_, _, setup) in zip(self.keys, self.checks)]


_FIXTURES = {f"{step}{scope}" for step in ("setup", "teardown")
             for scope in ("", "_method", "_class", "_function", "_module")}


def _is_mark(decorator, bindings):
    """Follow pytest.mark through this module's imports and aliases such as slow = pytest.mark.slow."""
    node = decorator.func if isinstance(decorator, ast.Call) else decorator
    root, _, rest = _name(node, {}).partition(".")
    match bindings.get(root):
        case (0, None, "pytest"):
            return rest.startswith("mark.")
        case (0, "pytest", "mark"):
            return bool(rest)
        case ast.Assign(value=value) if not rest:
            return _is_mark(value, {name: bound for name, bound in bindings.items() if name != root})
    return False


def _harmless(decorator, bindings):
    """Whether a decorated function runs only when a test names it. Fixtures can be requested from anywhere."""
    return (_is_mark(decorator, bindings)
            or _name(decorator, {}) in {"staticmethod", "classmethod", "property"} - bindings.keys())


@lru_cache(maxsize=64)
def _attributes(cls):
    return {n.attr for n in ast.walk(cls) if isinstance(n, ast.Attribute)}


def _surroundings(cls, fn, ran, bindings):
    """What can change a test from inside its class and the base classes in the same file.

    First what pytest or Python can run without the test asking for it: its names and its code. Then, for a test
    that uses its class, the code of everything else in there. `ran` names the class's passing tests.
    """
    first = [arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args)][:1]
    uses_class = bool(_reads(fn) & {*first, "super", "__class__"})
    active, used = [], set()
    for current in _classes(cls, bindings):
        active += [(ast.unparse(keyword), keyword) for keyword in current.keywords]
        active += [(ast.unparse(base), base) for base in current.bases
                   if not isinstance(bindings.get(_name(base, {})), ast.ClassDef)
                   and _name(base, {}) not in {"object", "unittest.TestCase"}]
        called = _attributes(current)
        for node in current.body:
            match node:
                case ast.Expr(value=ast.Constant()) | ast.Pass():
                    continue
                case ast.FunctionDef() | ast.AsyncFunctionDef():
                    if node is fn or (node.name in ran and node.name not in called):
                        continue
                    if node.name in _FIXTURES or not (
                            node.name in ran or all(_harmless(d, bindings) for d in node.decorator_list)):
                        active.append((" ".join([*(f"@{ast.unparse(d)}" for d in node.decorator_list), node.name]), node))
                case ast.ClassDef():
                    pass
                case (ast.Assign(targets=[ast.Name(id=name)], value=value)
                      | ast.AnnAssign(target=ast.Name(id=name), value=value)) if (
                          name != "pytestmark" and not name.startswith("__") and (value is None or _literal(value))):
                    pass
                case _:
                    active.append((ast.unparse(node), node))
            if uses_class:
                used.add(ast.dump(node))
    if cls.bases and _name(cls.bases[0], {}) == "unittest.TestCase":
        used = set()  # its setUp and assert methods are translated instead
    # An override of a base class's setup is an addition too, so count the names.
    return Counter(name for name, _ in active), frozenset(
        (ast.dump(node), frozenset()) for _, node in active), frozenset(used)


_UNITTEST = {"setUpModule", "tearDownModule", "setUpClass", "tearDownClass", "tearDown", "asyncSetUp", "asyncTearDown", "run"}
# Calls that only build a value. Every other call can change what a test sees.
_PURE = {"set", "frozenset", "dict", "list", "tuple", "range", "len", "int", "float", "str", "bytes", "bool", "sorted",
         "object", "min", "max", "sum", "zip", "enumerate", "print", "repr", "isinstance", "abs", "round", "any", "all"}
_PURE_MODULES = {"pathlib", "re", "decimal", "fractions", "datetime", "collections", "dataclasses", "functools",
                 "contextlib", "enum", "typing", "string", "math", "itertools", "json", "copy", "textwrap"}
_BUILTIN_FIXTURES = {"tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory", "capsys", "capfd", "caplog", "recwarn",
                     "capsysbinary", "capfdbinary", "subtests"}
_PATCHERS = {"monkeypatch", "mocker", "patch", "setattr", "delattr", "exec", "eval", "globals", "vars", "__dict__",
             "modules", "import_module", "reload", "getfixturevalue"}


def _arguments(fn):
    return {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}


def _requests(nodes, bindings, mark="usefixtures"):
    """The names in calls to a pytest mark, through the module's own aliases. None stands for one it cannot read."""
    found, seen, called, pending = set(), set(), set(), list(nodes)
    while pending:
        for node in ast.walk(pending.pop()):  # a call comes before its function
            if isinstance(node, ast.Name) and node.id not in seen:
                seen.add(node.id)
                if isinstance(bindings.get(node.id), (ast.Assign, ast.AnnAssign)) and bindings[node.id].value:
                    pending.append(bindings[node.id].value)
                elif mark == "getfixturevalue" and isinstance(bindings.get(node.id), (ast.FunctionDef, ast.ClassDef)):
                    pending.append(bindings[node.id])
            if mark == "getfixturevalue" and (isinstance(node, ast.Constant) and node.value == mark or isinstance(
                    node, ast.Attribute) and node.attr == mark and id(node) not in called):
                found.add(None)  # it can be called under another name
            if not isinstance(node, ast.Call):
                continue
            called.add(id(node.func))
            name = _name(node.func, {})
            if isinstance(alias := bindings.get(name), ast.Assign):
                name = _name(alias.value, {})
            if name.rpartition(".")[2] == mark:
                parts = list(node.args if mark == "usefixtures" else node.args[:1] + [
                    k.value for k in node.keywords if k.arg in {"argnames", "argname", None}])
                followed = set()
                while parts:
                    match parts.pop():
                        case ast.Constant(value=str(text)):
                            found |= {part.strip() for part in text.split(",")}
                        case ast.List(elts=items) | ast.Tuple(elts=items):
                            parts.extend(items)
                        case ast.Starred(value=item):
                            parts.append(item)
                        case ast.Name(id=name) if name not in followed and isinstance(bindings.get(name), ast.Assign):
                            followed.add(name)
                            parts.append(bindings[name].value)
                        case _:
                            found.add(None)
    return found


def _is_pure(call, bindings):
    if _is_mark(call, bindings):
        return True
    root = _name(call.func, {}).partition(".")[0]
    match bindings.get(root):
        case (0, module, name):
            return (module or name) in _PURE_MODULES
        case None:
            return root in _PURE - bindings.keys() and _name(call.func, {}) == root
    return False


def _acts(nodes, bindings):
    """Whether some code can change what a test sees, itself or through the functions it uses in the same file."""
    seen, pending = set(), list(nodes)
    while pending:
        node = pending.pop()
        for name in _reads(node) - seen:
            seen.add(name)
            if name in bindings and bindings[name] is None:
                return True
            if isinstance(bindings.get(name), (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                pending.append(bindings[name])
        for part in ast.walk(node):
            if (isinstance(part, ast.Call) and not _is_pure(part, bindings)) or isinstance(part, (ast.Global, ast.Nonlocal)) or (
                    isinstance(part, (ast.Attribute, ast.Subscript)) and not isinstance(part.ctx, ast.Load)):
                return True
    return False


def _tampers(fn, bindings):
    """Whether a test can itself replace the code it checks, also through functions in the same file."""
    pending, seen = list(fn), set()
    while pending:
        node = pending.pop()
        # Writing to an object that the test made is fine. Another name for something else is not such an object.
        made = {t.id for n in ast.walk(node) if isinstance(n, ast.Assign) and not isinstance(n.value, (ast.Name, ast.Attribute))
                for t in n.targets if isinstance(t, ast.Name)}
        for name in _reads(node) - seen:
            seen.add(name)
            if isinstance(bindings.get(name), (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                pending.append(bindings[name])
        for part in ast.walk(node):
            if isinstance(part, ast.Global):
                return True
            if isinstance(part, ast.Call):
                words = {n.id if isinstance(n, ast.Name) else n.attr for n in ast.walk(part.func)
                         if isinstance(n, (ast.Name, ast.Attribute))}
                if words & _PATCHERS or any(isinstance(bindings.get(w), tuple) and bindings[w][-1] in _PATCHERS for w in words):
                    return True
            elif isinstance(part, (ast.Attribute, ast.Subscript)) and not isinstance(part.ctx, ast.Load):
                if not _reads(part) & (made | {"self"}):
                    return True
    return False


def _targets(body, args, bindings):
    """What a test calls, also through the code it uses in the same file, and the product modules it imports from."""
    found, modules, seen, pending = set(), set(), set(), [(body, {*args, "self", "cls"})]
    while pending:
        code, made = pending.pop()
        nodes = [node for stmt in code for node in ast.walk(stmt)]
        scope = bindings | {a.asname or a.name.split(".")[0]: (getattr(n, "level", 0), getattr(n, "module", None), a.name)
                            for n in nodes if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        made = made | {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        made |= {n.name for n in nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        for name in {n.id for n in nodes if isinstance(n, ast.Name)} - made - seen:
            seen.add(name)
            value = scope.get(name)
            if isinstance(value, tuple) and (module := (value[1] or value[2] or "").split(".")[0]) not in sys.stdlib_module_names:
                modules.add((value[0], module))
            elif isinstance(value, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                pending.append(([value], set()))
        for node in nodes:
            if not isinstance(node, ast.Call) or _is_pure(node, scope):
                continue
            root, _, rest = _name(node.func, {}).partition(".")
            value, target = scope.get(root), ast.unparse(node.func)
            if isinstance(value, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not rest:
                continue  # its code is searched as well
            if root in made and "__" not in target:
                if rest:
                    found.add(("calls", "." + rest))  # a local name can change
                continue
            if target in {"pytest.raises", "pytest.approx", "pytest.warns", "pytest.param", "super"}:
                continue
            if isinstance(value, tuple) and "__" not in target:
                module = (value[0], (value[1] or value[2] or "").split(".")[0])
                if module[1] not in sys.stdlib_module_names | {"pytest"}:
                    target = module  # a product module may be used in new ways
            found.add(("calls", target))
    return frozenset(found), frozenset(("calls", module) for module in modules)


def _parts(body, bindings):
    """The steps of some code without its checks, and what they depend on. Moving a step elsewhere keeps it."""
    made = {n.id for stmt in body for n in ast.walk(stmt) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    uses = _dependencies(body, bindings, made)  # a local name hides the module's
    if uses is None:
        return frozenset()
    found = set(uses)
    for stmt in body:
        match stmt:
            case ast.Assert() | ast.Pass() | ast.Expr(value=ast.Constant()):
                continue
            case ast.Assign(targets=[ast.Name(id=name)], value=value):
                found.add((name, ast.dump(value)))
            case ast.Return(value=ast.AST() as value) | ast.Expr(value=ast.Yield(value=ast.AST() as value)):
                found.add(ast.dump(value))
            case _:
                found.add(ast.dump(stmt))
    return frozenset(found)


def _code(node, bindings, source, body=()):
    """One piece of code that acts on a test: its whole text with everything it uses, and its parts."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        node, body = copy.copy(node), node.body
        node.name = ""
    used = _dependencies([node], bindings)
    if used is None:  # a name with several definitions, so compare everything outside the tests
        used = tuple(ast.dump(n) for n in source.body if not getattr(n, "name", "").lower().startswith("test"))
    return ast.dump(node), used, _parts(body, bindings) if body else frozenset()


def _around(tree, conftests):
    """Work out what code can act on a test. Whatever is not known to be harmless counts.

    Returns a function that gives this code for one test and the classes it runs in.
    """
    always, fixtures, automatic = set(), {}, []
    for source in (*conftests, tree):  # the nearest definition of a fixture wins
        bindings = _bindings(source)

        def add(node, *more, bindings=bindings, source=source):
            if _acts([node, *more], bindings):
                always.add(_code(node, bindings, source))

        for node in source.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in _FIXTURES | _UNITTEST or node.name.startswith("pytest_"):
                    always.add((node.name, *_code(node, bindings, source)))
                    automatic.append((node, bindings))
                for mark in node.decorator_list:
                    if _harmless(mark, bindings):
                        continue
                    call = isinstance(mark, ast.Call)
                    options = {k.arg: k.value for k in mark.keywords} if call else {}
                    root, _, rest = _name(mark.func if call else mark, {}).partition(".")
                    known = (bindings.get(root), rest) in {((0, None, "pytest"), "fixture"), ((0, "pytest", "fixture"), "")}
                    if known and not (call and mark.args) and options.keys() <= {
                            "scope", "params", "ids", "name", "autouse"} and all(
                            isinstance(options.get(name, ast.Constant(None)), ast.Constant) for name in ("name", "autouse")):
                        name = options["name"].value if "name" in options else node.name
                        fixtures[name] = node, bindings, source
                        if "autouse" in options and options["autouse"].value:
                            automatic.append((node, bindings))
                            add(node, *node.body)
                    elif not (isinstance(bindings.get(root), tuple)
                              and (bindings[root][1] or bindings[root][2]) in _PURE_MODULES):
                        always.add(_code(node, bindings, source))
                        automatic.append((node, bindings))
            elif isinstance(node, ast.ClassDef):  # its body runs on import, its methods only for its own tests
                for part in (*node.decorator_list, *node.keywords, *node.body):
                    if not isinstance(part, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        add(part)
            elif "pytest_plugins" in {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}:
                always.add(_code(node, bindings, source))
            elif not isinstance(node, (ast.Import, ast.ImportFrom)):
                add(node)
    bindings = _bindings(tree)
    shared = {name for node, scope in automatic for name in _arguments(node) | _requests([node], scope, "getfixturevalue")}
    if isinstance(marks := bindings.get("pytestmark"), ast.AST):
        shared |= _requests([marks], bindings)
    known_code = {}

    def acting(fn, args, body, classes):
        marks = [*fn.decorator_list, *(d for owner in classes for d in owner.decorator_list)]
        marks += [s for owner in classes for s in owner.body if isinstance(s, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in s.targets)]
        inside = [m for owner in classes for m in owner.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and (m.name in _FIXTURES | _UNITTEST or not all(_harmless(d, bindings) for d in m.decorator_list))]
        methods = {m.name: m for owner in reversed(classes) for m in owner.body
                   if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m is not fn}
        reached, wanted = [*inside], [*inside, *body]
        while wanted:  # methods that these call on the class
            for name in {n.attr for n in ast.walk(wanted.pop()) if isinstance(n, ast.Attribute)} & methods.keys():
                wanted.append(methods[name])
                reached.append(methods.pop(name))
        found = always | {(m.name, *_code(m, bindings, tree)) for m in reached}
        if _tampers([*fn.decorator_list, *body], bindings):
            found.add(_code(ast.Module(body, []), bindings, tree, body))
        found |= {_code(d, bindings, tree) for d in fn.decorator_list if not _harmless(d, bindings)}
        tables = _requests(fn.decorator_list, bindings, "parametrize")
        requested = _requests(marks, bindings) | _requests([*body, *reached], bindings, "getfixturevalue") | shared
        pending = [*args, *requested, *(a for m in inside for a in _arguments(m))]
        if None in requested:  # a name that cannot be read can be any fixture
            pending.extend(fixtures)
        meanings = {}
        found |= {("hides", a, frozenset()) for a in args if isinstance(bindings.get(a), tuple)}
        seen = {None, "request", "self", "cls", *tables - fixtures.keys(), *_BUILTIN_FIXTURES - fixtures.keys()}
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            if name not in fixtures:
                found.add(("requests", name, frozenset()))
                meanings[f"fixture {name}"] = None
                continue
            fixture, *where = fixtures[name]
            result = fixture.body[-1]
            if name not in known_code:
                known_code[name] = _code(fixture, *where)
            meanings[f"fixture {name}"] = known_code[name][:2]
            if not (len(fixture.body) == 1 and isinstance(result, ast.Return) and result.value and _literal(result.value)):
                found.add(known_code[name])
            asked = _requests(fixture.body, where[0], "getfixturevalue")
            pending.extend(fixtures if None in asked else asked)
            pending.extend(_arguments(fixture) - {name})
        return frozenset(found), meanings

    return acting


def _names(args, body, bindings):
    """What each name in a test stands for: an import, a definition or a local value."""
    found = _dependencies(body, bindings)
    names = {None: "ambiguous"} if found is None else dict(found)
    if "*" in bindings:  # it can replace any name
        names["*"] = str(bindings["*"])
    names |= dict.fromkeys(args, "local")
    for node in (node for stmt in body for node in ast.walk(stmt)):
        match node:
            case ast.Import() | ast.ImportFrom():
                names |= {a.asname or a.name.split(".")[0]: (getattr(node, "level", 0), getattr(node, "module", None), a.name)
                          for a in node.names}
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
                names[node.name] = ast.dump(node)
            case ast.Name(id=name, ctx=ast.Store()) | ast.ExceptHandler(name=str(name)) | ast.MatchAs(
                    name=str(name)) | ast.MatchStar(name=str(name)) | ast.MatchMapping(rest=str(name)):
                names[name] = "local"
    return names


def _allows(old, acting, names, called):
    """Whether a replacement means the same by the names it shares with the old test, and nothing new acts on it."""
    before, after = dict(old.names), dict(names)
    if any(name in after and after[name] != before.get(name) for name in (None, "*")) or any(after[name] != before[name] for name in before.keys() & after.keys()):
        return False
    return all(code in old.acting or (code[-1] and code[-1] <= old.own | called) for code in acting)


def _suite(files, passed):
    """Index only tests with a passing witness. A partial table cannot witness all rows."""
    counts = Counter(n.partition("[")[0] for n in passed)
    fixtures = {p.rpartition("/")[0]: _bindings(t) for p, t in files.items() if p.endswith("conftest.py")}
    for path, tree in files.items():
        bindings = _bindings(tree)
        above = sorted(p for p in files if p.endswith("conftest.py") and p != path
                       and path.startswith(p.removesuffix("conftest.py")))
        around = _around(tree, [files[p] for p in above])
        for name, fn, cls in _tests(tree):
            node = f"{path}::{name}"
            if not counts[node]:
                continue
            body = fn.body
            args = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)]
            requests = args[1:] if cls else args
            scope = bindings.copy()
            if cls:
                args = args[1:]
                if cls.bases and _name(cls.bases[0], {}) == "unittest.TestCase":
                    setup = [s for method in cls.body if getattr(method, "name", "") == "setUp" for s in method.body]
                    body = [_Unittest().visit(copy.deepcopy(s)) for s in setup + body]
                    scope["pytest"] = (0, None, "pytest")
                elif not any(_bindings(owner).get(fn.name) is fn for owner in _classes(cls, bindings)):
                    continue
            elif bindings.get(fn.name) is not fn:
                continue
            steps = body
            rows = list(_rows(fn, bindings))
            if rows and len(rows) != counts[node]:
                continue
            values = {k: v.value for k, v in bindings.items() if isinstance(v, ast.Assign) and _literal(v.value)}
            for arg in args:
                fixture = scope.get(arg, fixtures.get(path.rpartition("/")[0], {}).get(arg))
                if (isinstance(fixture, ast.FunctionDef) and len(fixture.decorator_list) == 1
                        and _name(fixture.decorator_list[0], {}) == "pytest.fixture"
                        and isinstance(fixture.body[-1], ast.Return)):
                    result = fixture.body[-1].value
                    if result and len(fixture.body) == 1 and _literal(result):
                        values[arg] = result
                    elif _name(result, {}) == arg:
                        body = fixture.body[:-1] + body
                        scope.pop(arg, None)
                        args = [a for a in args if a != arg]
            known = {name: value for name, value in scope.items() if name not in args}  # an argument hides them
            checks = [pair for row in rows or [{}] for pair in _checks(
                body, known, values | row, history=_History(values | row, getattr(tree, "files", frozenset())))]
            table = Counter(tuple(map(ast.unparse, row.values())) for row in rows)
            items = Counter(ast.unparse(item) for stmt in body if isinstance(stmt, ast.For)
                            for item in _items(stmt.iter, bindings) or ())
            keys = ()
            active, code, used = Counter(), frozenset(), frozenset()
            if cls:
                ran = {n.name for owner in _classes(cls, bindings) for n in owner.body
                       if hasattr(n, "name") and counts[f"{path}::{cls.name}::{n.name}"]}
                active, code, used = _surroundings(cls, fn, ran, bindings)
            if _dependencies([fn], bindings) is not None:
                keys = (tuple(_key(args, body, scope, stmt, expr) for stmt, expr, _ in checks)
                        if checks and not (rows or items) else (_key(args, body, scope),))
                keys = () if None in keys else tuple((key, used) for key in keys)
            calls, helpers = _calls(fn, bindings)
            own = _parts(steps, bindings)
            own |= {part[1] for part in own if isinstance(part, tuple) and len(part) == 2}
            own |= {ast.dump(ast.Name(part[0], ast.Load())) for part in own if isinstance(part, tuple)}
            calls_now, products = _targets([*steps, *fn.decorator_list], requests, bindings)
            acting, meanings = around(fn, requests, steps, _classes(cls, bindings) if cls else ())
            yield node, _Test(checks, table, items, keys, calls,
                              {name: _work(helper, bindings) for name, helper in helpers.items()}, active,
                              code | {(text, frozenset()) for text in used} | acting | {
                                  (call, frozenset([call])) for call in calls_now}, own | calls_now | products,
                              frozenset((_names(requests, steps, bindings) | meanings).items()))


def _missing(old, new, moved=None, *, named=False):
    if not new.rows and old.items - new.items:
        return "loop item " + next(iter(old.items - new.items))
    if old.rows - new.rows:
        return "parameter row " + str(next(iter(old.rows - new.rows)))
    if not new.keys and old.keys:
        return "unambiguous bindings"
    # Without checks, what a test runs is all it proves. A new name for a call keeps the number.
    if not old.checks and not new.checks and len(new.calls) < len(old.calls) and (gone := old.calls - new.calls):
        return "call to " + min(gone)
    for name in old.helpers.keys() & new.helpers.keys():
        if len(new.helpers[name]) < len(old.helpers[name]) and (gone := old.helpers[name] - new.helpers[name]):
            return f"use of {min(gone)} in {name}"
    remaining = [(expr, setup) for _, expr, setup in new.checks]
    apart, split = None, False
    for index, (stmt, expr, setup) in enumerate(old.checks):
        for i, (candidate, steps) in enumerate(remaining):
            # The rows of a new table run apart, so each needs everything that led to its check.
            same = _within(setup, steps) if named and old.rows else setup == steps
            if _covers(expr, candidate) and (same or not new.rows):
                remaining.pop(i)
                if not _within(setup.changed, steps):
                    apart = apart or stmt
                break
        else:
            if moved and old.keys and not (old.rows or old.items):
                key = old.keys[index]
                if moved.holds(key, old.keys.count(key), setup.repeated):
                    split = True
                    continue
            return stmt
    return apart if split else None  # the checks that stay need what led to them too


def resolve(findings, modules, originals, outcomes):
    """Only a preserved replay can supply the original passing node IDs."""
    if not outcomes:
        raise ValueError("missing candidate pytest outcomes; check the reporter and retry")
    passed = {node for node, result in outcomes.items() if result == "passed"}
    sources = {path: text for path, _, _, text in modules.values()}
    before = dict(_suite({path: tree for path, tree, _, _ in modules.values()}, originals))
    after = dict(_suite({path: tree for path, (_, _, tree, _) in modules.items()}, passed))
    lost = {node.partition("[")[0]: node for node in sorted(originals - passed)}
    called = frozenset(part for test in before.values() for part in test.own if part[0] == "calls")
    failed, equals, groups = {}, {}, {}
    for test in after.values():
        groups.setdefault((test.acting, test.names), []).append(test)
    for node in sorted(lost.keys() | before.keys()):
        old, new = before.get(node), after.get(node)
        path = node.split("::")[0]
        if old:  # only a test that nothing new or changed acts on can stand in for this one
            allowed = old.acting, old.own, old.names  # moving the test's own setup to a fixture is fine
            if allowed not in equals:
                same = [test for group, tests in groups.items() if _allows(old, *group, called) for test in tests]
                equals[allowed] = _Moved([test for test in same if not test.rows]), [test for test in same if test.rows]
            replacements, cases = equals[allowed]
        if new and old:
            gained = new.active - old.active
            problem = f"its class gained {min(gained)}" if gained else _missing(old, new, replacements, named=True)
            if not problem and (node not in lost or new.rows):
                continue
            if not problem:
                problem = lost[node]
        elif old:
            counts, repeated = Counter(old.keys), old.repeated() or [(key, ()) for key in old.keys]
            if old.keys and not old.rows and all(replacements.holds(key, counts[key], again) for key, again in repeated):
                continue
            if old.checks and any(not _missing(old, t) for t in cases):
                continue
            problem = old.checks[0][0] if old.checks else "passing replacement"
        else:
            problem = "passing replacement"
        if isinstance(problem, ast.AST):
            problem = ast.get_source_segment(sources[path], problem) or ast.unparse(problem)
        rule = "removed-test-fn" if node in lost and not new else "removed-assert"
        message = f"could not match {lost.get(node, node)}: {problem}"
        failed.setdefault(path, Finding(rule, Severity.WARN, message, file=path, evidence=problem))
    for finding in findings:
        if finding.file in modules and finding.severity == Severity.WARN:
            path, before_tree, after_tree, _ = modules[finding.file]
            if finding.rule in _REMOVALS:
                if path in failed:
                    finding = replace(finding, message=failed[path].message)
                elif not before_tree.body or any(n.startswith(path + "::") for n in before):
                    finding = replace(finding, severity=Severity.INFO,
                                      message="original checks matched passing tests and replay was preserved")
            elif finding.rule == "added-skip" and _platform_only(after_tree, finding.file, passed):
                finding = replace(finding, severity=Severity.INFO, message="platform condition false; test passed here")
        yield finding
    existing = {(f.file, f.rule) for f in findings}
    yield from (f for f in failed.values() if (f.file, f.rule) not in existing)
