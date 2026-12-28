"""Fake-pass signals: hard exits that short-circuit a test run, coverage kills."""
from __future__ import annotations

import ast
import re
import warnings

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
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # such as an invalid escape in the checked code
            nodes = list(ast.walk(ast.parse("\n".join(lines))))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return [line for line in f.added if _PY_EXIT.search(line)]
    names = {}
    for node in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            prefix = f"{node.module}." if isinstance(node, ast.ImportFrom) else ""
            names.update({alias.asname or alias.name: prefix + alias.name for alias in node.names})
    added = set(f.added_line_numbers)
    calls = [node for node in nodes if isinstance(node, ast.Call) and _exits(node, names)]
    rows = (added.intersection(range(call.lineno, call.end_lineno + 1)) for call in calls)
    return [lines[min(found) - 1] for found in rows if found]


def _exits(call: ast.Call, names: dict[str, str]) -> bool:
    name = ast.unparse(call.func)
    first, dot, rest = name.partition(".")
    name = names.get(first, first) + dot + rest
    if name == "sys.exit":  # sys.exit(1) is a real failure
        return not call.args or (isinstance(call.args[0], ast.Constant) and call.args[0].value in (0, None))
    if name in ("exec", "eval", "compile") and call.args:
        return any(isinstance(part, ast.Constant) and isinstance(part.value, str) and _PY_EXIT.search(part.value)
                   for part in ast.walk(call.args[0]))
    return name in ("os._exit", "pytest.exit")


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
