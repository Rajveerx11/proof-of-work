"""Parse a git changeset into the frozen Diff/DiffFile contract via git plumbing.

`--name-status -z` supplies authoritative statuses/rename/copy paths. Full-context
patches supply candidate lexical context and added-line coordinates. Copies also
use a no-renames patch for the entire destination; staged diffs use only the index.
"""
from __future__ import annotations

import difflib
import fnmatch
import os
import re
import stat
import subprocess
from pathlib import Path

from ..types import Diff, DiffFile
from . import budget

_FULL_CONTEXT = "--unified=2147483647"

_TEST_DIR_MARKERS = ("/tests/", "/test/", "/__tests__/")
_LANG = {
    ".py": "python",
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js",
    ".ts": "ts", ".tsx": "ts", ".mts": "ts", ".cts": "ts",
    ".mjsx": "js", ".cjsx": "js", ".mtsx": "ts", ".ctsx": "ts",
}
_JS_TEST_SUFFIX = re.compile(r"\.(?:test|spec)\.[cm]?[jt]s(?:x)?$")
_PY_NORECURSEDIRS = ("*.egg", ".*", "_darcs", "build", "CVS", "dist",
                     "node_modules", "venv", "{arch}")


def _language(path: str) -> str:
    _, ext = os.path.splitext(path)
    return _LANG.get(ext.lower(), "")


def _is_test(path: str) -> bool:
    # Git uses '/' separators; a backslash is a literal filename character.
    low = path.lower()
    base = low.rsplit("/", 1)[-1]
    if base.startswith("test_") and base.endswith(".py"):
        return True
    if base.endswith("_test.py"):
        return True
    if any(m in "/" + low for m in _TEST_DIR_MARKERS):
        return True
    return bool(_JS_TEST_SUFFIX.search(base))


def _test_discovery(path: str) -> str:
    """Known default collection family, not proof of custom collection/configuration."""
    base = path.rsplit("/", 1)[-1]
    directories = path.split("/")[:-1]
    # pytest has a literal .py guard followed by platform-aware filename matching.
    if base.endswith(".py") and any(fnmatch.fnmatch(base, pattern)
                                    for pattern in ("test_*.py", "*_test.py")):
        return "" if any(fnmatch.fnmatch(part, pattern) for part in directories
                         for pattern in _PY_NORECURSEDIRS) else "python"
    if _language(path) in ("js", "ts") and (
        _JS_TEST_SUFFIX.search(base) or "__tests__" in directories
    ):
        # __tests__ is a Jest default, not a Vitest default.
        return "" if "node_modules" in directories else "js"
    return ""


class GitError(RuntimeError):
    """Git could not supply the evidence needed by the gate."""


def _git(root: str, *args: str) -> str:
    """Run git plumbing; raise on errors so an incomplete diff cannot pass."""
    timeout = budget.remaining(60, cleanup=args[:2] == ("worktree", "remove"))
    try:
        cp = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-c", "diff.suppressBlankEmpty=false", *args],
            cwd=root, capture_output=True, check=False, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        if timeout < 60:
            raise budget.BudgetExceeded() from exc
        raise GitError("git command exceeded 60 seconds; check repository size and rerun") from exc
    except (OSError, ValueError) as exc:
        raise GitError(f"git unavailable: {exc}") from exc
    if cp.returncode != 0:
        if args[:2] == ("merge-base", "--all") and cp.returncode == 1:
            return ""  # No visible common ancestor. A shallow boundary may hide one.
        detail = cp.stderr.decode("utf-8", errors="replace").strip()
        if args[:2] == ("worktree", "add"):
            detail += ("; worktree creation requires writable Git metadata; "
                       "read-only .git is unsupported for base measurement/staged execution")
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    # No universal newline conversion: CRs may belong to NUL-delimited paths.
    return cp.stdout.decode("utf-8", errors="surrogateescape")


def _parse_name_status(out: str) -> list[tuple[str, str, str]]:
    """-> [(status, path, old_path)]; retain C and reject incomplete/unmerged input."""
    if out and not out.endswith("\0"):
        raise ValueError("unterminated Git name-status output")
    toks = out.split("\0")[:-1]
    i, files = 0, []
    while i < len(toks):
        st = toks[i]
        if not re.fullmatch(r"[ADMT]|[RC](?:\d{1,3})?", st):
            raise ValueError("unsupported or unmerged Git status")
        code = st[0]
        count = 2 if code in ("R", "C") else 1
        paths = toks[i + 1:i + count + 1]
        if len(paths) != count or not all(paths):
            raise ValueError("incomplete Git name-status paths")
        if count == 2:
            files.append((code, paths[1], paths[0]))
        else:
            files.append(("M" if code == "T" else code, paths[0], ""))
        i += count + 1
    return files


def _patch_path(value: str) -> str | None:
    """Decode Git's C-quoted patch path; name-status paths are already raw/NUL-delimited."""
    if value == "/dev/null":
        return None
    if value.startswith('"'):
        raw = bytearray()
        i = 1
        escapes = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13}
        while i < len(value) and value[i] != '"':
            if value[i] != "\\":
                raw.extend(value[i].encode("utf-8", "surrogateescape"))
                i += 1
                continue
            i += 1
            if i >= len(value):
                raise ValueError("unterminated quoted Git path escape")
            if value[i] in "01234567":
                end = i + 1
                while end < min(i + 3, len(value)) and value[end] in "01234567":
                    end += 1
                raw.append(int(value[i:end], 8))
                i = end
            else:
                raw.extend(bytes([escapes[value[i]]]) if value[i] in escapes else
                           value[i].encode("utf-8", "surrogateescape"))
                i += 1
        if i == len(value):
            raise ValueError("unterminated quoted Git path")
        value = raw.decode("utf-8", "surrogateescape")
    else:
        value = value.split("\t", 1)[0]  # Git appends a tab to unquoted spaced headers.
    return value[2:] if value[:2] in ("a/", "b/") else value


def _parse_unified(
    out: str, *, context: dict[str, tuple[list[str], list[int]]] | None = None,
) -> dict[str, tuple[list[str], list[str]]]:
    """path -> (added, removed); optionally capture full-context candidate + positions.

    Only full-context Git patches may supply ``context``. Partial corpus patches
    still use the original added/removed-only contract.
    """
    added: dict[str, list[str]] = {}
    removed: dict[str, list[str]] = {}
    old = new = key = None
    in_hunk = False
    new_line = 0
    for line in out.split("\n"):
        if line.startswith("diff --git "):
            old = new = key = None
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
            if context is not None:
                match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
                if match is None:
                    raise ValueError("invalid Git hunk coordinates")
                new_line = int(match.group(1))
        elif not in_hunk and line.startswith("--- "):
            old = _patch_path(line[4:])
        elif not in_hunk and line.startswith("+++ "):
            new = _patch_path(line[4:])
            key = new if new is not None else old
            if key is not None:
                added.setdefault(key, [])
                removed.setdefault(key, [])
                if context is not None:
                    context.setdefault(key, ([], []))
        elif in_hunk and key is not None and line.startswith("+"):
            added[key].append(line[1:])
            if context is not None:
                context[key][0].append(line[1:])
                context[key][1].append(new_line)
                new_line += 1
        elif in_hunk and key is not None and line.startswith("-"):
            removed[key].append(line[1:])
        elif in_hunk and key is not None and line.startswith(" ") and context is not None:
            context[key][0].append(line[1:])
            new_line += 1
    return {k: (added.get(k, []), removed.get(k, [])) for k in added.keys() | removed.keys()}


def parse_patch(text: str) -> Diff:
    """Parse a stored unified-diff patch into the Diff contract (for the learning corpora).

    Reuses _parse_unified for the added/removed lines and derives A/M/D status from the
    ---/+++ dev/null markers. Renames are not reconstructed — corpus patches use plain
    add/modify/delete, which is all the loop needs.
    """
    lines_by_path = _parse_unified(text)
    status: dict[str, str] = {}
    old = new = None
    in_hunk = False
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            old = new = None
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
        elif not in_hunk and line.startswith("--- "):
            old = _patch_path(line[4:])
        elif not in_hunk and line.startswith("+++ "):
            new = _patch_path(line[4:])
            key = new if new is not None else old
            if key is not None:
                status[key] = "A" if old is None else "D" if new is None else "M"
    files: list[DiffFile] = []
    for path, (added, removed) in sorted(lines_by_path.items()):
        files.append(DiffFile(
            path=path, status=status.get(path, "M"),
            added=list(added), removed=list(removed),
            is_test=_is_test(path), language=_language(path),
        ))
    return Diff(files=files)


def _commits(root: str, base_ref: str) -> tuple[str, str, str]:
    """Pin policy and candidate once and require a provably unique merge base."""
    try:
        policy = _git(root, "rev-parse", "--verify", "--end-of-options",
                      f"{base_ref}^{{commit}}").strip()
        candidate = (policy if base_ref == "HEAD" else
                     _git(root, "rev-parse", "--verify", "HEAD^{commit}").strip())
    except GitError as exc:
        raise GitError(f"cannot resolve --base or HEAD; check the ref and fetch its history: {exc}") from exc
    bases = _git(root, "merge-base", "--all", policy, candidate).strip().splitlines()
    if len(bases) > 1:
        raise GitError("multiple merge bases; merge or rebase onto the reviewed --base and retry")
    # A visible ancestor path proves the answer even in a shallow clone. Otherwise
    # a boundary can hide the fork or a second equally good merge base.
    if not bases or bases[0] not in (policy, candidate):
        if _git(root, "rev-parse", "--is-shallow-repository").strip() != "false":
            raise GitError("cannot prove a unique merge base in this shallow checkout; fetch full "
                           "history (git fetch --unshallow or actions/checkout fetch-depth: 0)")
        if not bases:
            raise GitError("--base and HEAD have no common ancestor; choose a related policy commit")
    return policy, bases[0], candidate


def _diverged_paths(root: str, diff: Diff, cached: list[str], untracked: set[str]) -> list[str]:
    """Find paths changed differently on both sides. A copy leaves its source intact."""
    def changed_since_policy(*revisions: str) -> set[str]:
        out = _git(root, "diff", "--name-status", "-z", "--no-renames", *revisions, "--")
        return {path for _, path, _ in _parse_name_status(out)}

    branch = {f.path for f in diff.files}
    branch.update(f.old_path for f in diff.files if f.status == "R")
    shared = branch & changed_since_policy(diff.base_commit, diff.comparison_commit)
    if not shared:
        return []
    # Identical tracked results (e.g. a cherry-pick) need no reconciliation.
    return sorted(shared & (changed_since_policy(*cached, diff.base_commit) | untracked))


def collect_diff(root: str, base_ref: str = "HEAD", *, staged: bool = False,
                 include_untracked: bool = False) -> Diff:
    if staged and include_untracked:
        raise ValueError("--include-untracked cannot combine with --staged")
    policy, commit, candidate = _commits(root, base_ref)
    cached = ["--cached"] if staged else []
    moves = ["--find-renames", "--find-copies", "--find-copies-harder"]
    status_out = _git(root, "diff", "--name-status", "-z", *moves, *cached, commit, "--")
    # Force raw textual diffing. A changeset-controlled .gitattributes file must not
    # suppress detector input with ``-diff`` or invoke a textconv/external driver.
    # _patch_path strips a/ and b/. Pin both headers so user preferences
    # cannot detach hunks from the paths returned by --name-status.
    patch_options = (
        _FULL_CONTEXT, "--src-prefix=a/", "--dst-prefix=b/",
        "--no-color", "--text", "--no-ext-diff", "--no-textconv",
    )
    unified_out = _git(root, "diff", *patch_options, *moves, *cached, commit, "--")

    context: dict[str, tuple[list[str], list[int]]] = {}
    lines_by_path = _parse_unified(unified_out, context=context)
    statuses = _parse_name_status(status_out)
    # A C100 patch contains no source lines. A copy introduces all destination
    # content, not just the edits relative to the still-existing source. Diffing
    # without move detection also respects --cached and Git's raw-text safeguards.
    copy_context: dict[str, tuple[list[str], list[int]]] = {}
    copies = (_parse_unified(_git(
        root, "diff", *patch_options, "--no-renames", *cached, commit, "--",
    ), context=copy_context) if any(status == "C" for status, _, _ in statuses) else {})
    files: list[DiffFile] = []
    for status, path, old_path in statuses:
        added, removed = (copies.get(path, ([], [])) if status == "C" else
                          lines_by_path.get(path, ([], [])))
        files.append(DiffFile(
            path=path, status=status, old_path=old_path,
            added=list(added), removed=list(removed),
            is_test=_is_test(path) or _is_test(old_path),
            language=_language(path) or _language(old_path),
            candidate_lines=(copy_context if status == "C" else context).get(path, (None, []))[0],
            added_line_numbers=(copy_context if status == "C" else context).get(path, (None, []))[1],
        ))
    untracked = _include_untracked(root, files) if include_untracked else set()
    diff = Diff(files=files, base_ref=base_ref, base_commit=policy,
                comparison_commit=commit, candidate_commit=candidate)
    if policy != commit and files:
        diff.diverged_paths = _diverged_paths(root, diff, cached, untracked)
    return diff


def _include_untracked(root: str, files: list[DiffFile]) -> set[str]:
    """Read non-ignored additions without modifying Git metadata or following links."""
    from .suites import contained

    paths = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if paths and not paths.endswith("\0"):
        raise ValueError("unterminated Git untracked paths")
    names = paths.split("\0")[:-1]
    for path in names:
        target = Path(root) / path
        contained(root, str(Path(path).parent).replace(os.sep, "/"))
        mode = target.lstat().st_mode
        if stat.S_ISLNK(mode):
            content = os.fsencode(os.readlink(target))
        elif stat.S_ISREG(mode):
            # O_NONBLOCK also prevents a replaced file/FIFO from hanging the gate.
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError(f"untracked path is not a regular file: {path}")
                content = stream.read()
        else:
            raise ValueError(f"unsupported untracked file type: {path}")
        lines = content.decode("utf-8", "surrogateescape").split("\n")
        if lines[-1] == "":
            lines.pop()
        previous = next((file for file in files if file.path == path), None)
        if previous is not None:
            # A staged deletion can leave an untracked replacement at the same path.
            if previous.status != "D":
                raise ValueError(f"ambiguous tracked/untracked path: {path}")
            files.remove(previous)
        before = previous.removed if previous else []
        added, removed, numbers = [], [], []
        for tag, i, j, k, end in difflib.SequenceMatcher(None, before, lines, autojunk=False).get_opcodes():
            if tag in ("replace", "delete"):
                removed.extend(before[i:j])
            if tag in ("replace", "insert"):
                added.extend(lines[k:end])
                numbers.extend(range(k + 1, end + 1))
        if previous and not added and not removed:
            continue
        files.append(DiffFile(path=path, status="M" if previous else "A", added=added,
                              removed=removed, is_test=_is_test(path), language=_language(path),
                              candidate_lines=lines, added_line_numbers=numbers))
    return set(names)
