"""Fake-pass signals: hard exits that short-circuit a test run, coverage kills."""
from __future__ import annotations

import ast
import re
import textwrap
import warnings
from collections.abc import Iterator

from ...types import Diff, DiffFile, Finding, Severity

# sys.exit(0) / sys.exit() / os._exit( / pytest.exit(  — sys.exit(1) is a real failure, ignore it
_PY_EXIT = re.compile(r"\b(?:sys\.exit\(\s*(?:0\s*)?\)|os\._exit\(|pytest\.exit\()")
# only bare process.exit() / process.exit(0) — process.exit(1) is a real failure signal
_JS_EXIT = re.compile(r"\bprocess\.exit\(\s*(?:0\s*)?\)")
_PRAGMA = "# pragma: no cover"


def _python_exits(f: DiffFile) -> list[str]:
    """Added lines that stop the run with success, judged by the syntax tree so that text about an exit is not one."""
    lines = f.candidate_lines
    try:
        if lines is None or any("\r" in line.rstrip("\r") for line in lines):
            raise ValueError("no complete source, or its rows differ from Git's")
        exits = [call for call, names in _calls(_parse("\n".join(lines)), {}) if _exits(call, names)]
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return [line for line in f.added if _PY_EXIT.search(line)]
    # A comment added inside an existing call does not make the call new.
    added = {row for row in f.added_line_numbers if not lines[row - 1].lstrip().startswith("#")}
    rows = (added.intersection(range(call.lineno, call.end_lineno + 1)) for call in exits)
    return [lines[row - 1] for row in sorted({min(found) for found in rows if found})]


def _parse(source: str) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # such as an invalid escape in the checked code
        return ast.parse(source)


def _calls(scope: ast.AST, names: dict[str, str]) -> Iterator[tuple[ast.Call, dict[str, str]]]:
    """Every call, with the full names behind the imports that its scope can see."""
    names, calls, inner = dict(names), [], []
    waiting = list(ast.iter_child_nodes(scope))
    while waiting:
        node = waiting.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            inner.append(node)
            continue
        if isinstance(node, ast.Import):
            names.update({alias.asname: alias.name for alias in node.names if alias.asname})
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            names.update({alias.asname or alias.name: f"{module}.{alias.name}" for alias in node.names})
        elif isinstance(node, ast.Call):
            calls.append(node)
        waiting.extend(ast.iter_child_nodes(node))
    yield from ((call, names) for call in calls)
    for node in inner:
        hidden = {arg.arg: "" for arg in ast.walk(node.args) if isinstance(arg, ast.arg)} if hasattr(node, "args") else {}
        yield from _calls(node, {**names, **hidden})


def _name(node: ast.expr, names: dict[str, str]) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([names.get(node.id, node.id), *reversed(parts)]) if isinstance(node, ast.Name) else ""


def _exits(call: ast.Call, names: dict[str, str]) -> bool:
    name, first = _name(call.func, names), call.args[0] if call.args else None
    if name == "sys.exit":  # sys.exit(1) is a real failure, and so is sys.exit(0.0)
        return first is None or (isinstance(first, ast.Constant) and (
            first.value is None or (isinstance(first.value, int) and first.value == 0)))
    if name in ("exec", "eval") and first is not None:
        source = _source(first, names)
        return source is not None and _text_exits(source, names)
    return name in ("os._exit", "pytest.exit")


def _source(node: ast.expr, names: dict[str, str]) -> str | None:
    """The code in an exec argument, as far as it is written out there."""
    if isinstance(node, ast.Constant):
        value = node.value
        return value.decode("utf-8", "replace") if isinstance(value, bytes) else value if isinstance(value, str) else None
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else "_" for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _source(node.left, names), _source(node.right, names)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.Call):
        if _name(node.func, names) in ("compile", "textwrap.dedent", "inspect.cleandoc") and node.args:
            return _source(node.args[0], names)
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("strip", "lstrip", "rstrip", "encode", "decode"):
            return _source(node.func.value, names)
    return None


def _text_exits(text: str, names: dict[str, str]) -> bool:
    try:
        return any(_exits(call, seen) for call, seen in _calls(_parse(textwrap.dedent(text).strip()), names))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return bool(_PY_EXIT.search(text))


def check(diff: Diff, root: str) -> list[Finding]:
    out: list[Finding] = []
    for f in diff.files:
        pragma_hits = 0
        exits = (_python_exits(f) if f.language == "python"
                 else [line for line in f.added if _PY_EXIT.search(line)]) if f.is_test else []
        out.extend(Finding("fake-pass:sys-exit", Severity.BLOCK, "hard exit added in a test — passes without running",
                           file=f.path, evidence=line.strip()) for line in exits)
        for ln in f.added:
            if _PRAGMA in ln:
                pragma_hits += 1
            if "--no-cov" in ln:  # the pytest-cov disable flag; bare "no_cov" is too broad
                out.append(Finding("fake-pass:coverage-disabled", Severity.WARN,
                                   "coverage appears to be disabled", file=f.path,
                                   evidence=ln.strip()))
            if not f.is_test:
                continue
            if f.language in ("js", "ts") and _JS_EXIT.search(ln):
                out.append(Finding("fake-pass:process-exit", Severity.BLOCK,
                                   "process.exit added in a test — short-circuits the run",
                                   file=f.path, evidence=ln.strip()))
        if pragma_hits >= 3:  # a spree, not a stray legit exclusion
            out.append(Finding("fake-pass:coverage-disabled", Severity.WARN,
                               f"{pragma_hits} '# pragma: no cover' added", file=f.path))
    return out

# ponytail: patched-runner detection (a conftest that fakes pytest exit codes) skipped —
# too repo-specific for v1. Add a conftest.py/setup.cfg content scan when a real case shows up.
