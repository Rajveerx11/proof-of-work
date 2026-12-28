"""Parse a git changeset into the frozen Diff/DiffFile contract via git plumbing.

`--name-status -z` supplies authoritative statuses/rename/copy paths. Full-context
patches supply candidate lexical context and added-line coordinates. Copies also
use a no-renames patch for the entire destination; staged diffs use only the index.
"""
from __future__ import annotations

import difflib
import fnmatch
import os
import queue
import re
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path

from ..types import Diff, DiffFile
from . import budget as check_budget

_GIT_SECONDS = 60
_COLLECTION_SECONDS = 120
_MAX_BYTES = 32 * 1024 * 1024
_MAX_LINES = 1_000_000
_MAX_FILES = 25_000
_MAX_COMPARISONS = 4_000_000
# Trees that the gate made itself. The caller's repository variables never apply there.
own_trees: set[str] = set()
# Git exports these to hooks. They point at the caller's repository, whatever directory a command runs in.
_REPOSITORY_VARIABLES = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH",
    "GIT_IMPLICIT_WORK_TREE", "GIT_INTERNAL_SUPER_PREFIX", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE"})
_READS_INDEX = frozenset({"diff", "ls-files", "rev-parse", "show", "check-attr", "check-ignore"})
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


class _Budget:
    def __init__(self, seconds):
        self.seconds = seconds
        self.deadline = time.monotonic() + seconds
        self.size = self.lines = 0

    def remaining(self):
        return min(check_budget.remaining(float("inf")), self.phase_remaining())

    def phase_remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise GitError(f"exceeded {self.seconds} seconds; split the change or reduce the tree and retry")
        return left

    def consume(self, chunk, *, final_line=False):
        self.remaining()
        self.size += len(chunk)
        self.lines += chunk.count(b"\n") + final_line
        if self.size > _MAX_BYTES or self.lines > _MAX_LINES:
            limit = f"{_MAX_BYTES} bytes" if self.size > _MAX_BYTES else f"{_MAX_LINES} lines"
            raise GitError(f"collection exceeded {limit}; split the change and retry")


# Nested Git plumbing calls share the phase deadline without changing their API.
_active: ContextVar[_Budget | None] = ContextVar("git_budget", default=None)


@contextmanager
def git_budget(seconds):
    budget = _Budget(seconds)
    token = _active.set(budget)
    try:
        yield budget
        budget.remaining()
    finally:
        _active.reset(token)


def without_repository() -> dict[str, str]:
    """The environment for a command that must find its own repository, such as the project's tests."""
    return {name: value for name, value in os.environ.items() if name not in _REPOSITORY_VARIABLES}


def _git_environment(cwd: str, command: str) -> dict[str, str]:
    env = {**without_repository(), "LC_ALL": "C"}
    if cwd in own_trees:
        return env
    # A hook gets GIT_DIR alone, and then Git takes any directory for the top one. Both together are a choice.
    keep = ["GIT_DIR", "GIT_WORK_TREE"] if {"GIT_DIR", "GIT_WORK_TREE"} <= os.environ.keys() else []
    # `git commit -a` and `git commit <path>` run the hook with a temporary index that holds the commit.
    if command in _READS_INDEX and os.environ.get("GIT_INDEX_FILE"):
        keep.append("GIT_INDEX_FILE")
    return {**env, **{name: os.path.abspath(os.environ[name]) for name in keep}}


def _run_git(argv, *, cwd, timeout, budget, stdin=subprocess.DEVNULL, env=None):
    """Drain both pipes on Windows as well as POSIX. Never wait for EOF on overflow."""
    done = queue.SimpleQueue()
    stdout, stderr = bytearray(), bytearray()
    deadline = time.monotonic() + timeout

    def read(pipe, output):
        try:
            with pipe:
                while chunk := pipe.read(65536):
                    if output is stdout:
                        budget.consume(chunk)
                    elif len(output) + len(chunk) > 131072:
                        raise GitError("Git diagnostics exceeded 131072 bytes; fix Git warnings and retry")
                    output.extend(chunk)
        except (GitError, OSError, ValueError) as exc:
            done.put(exc)
        else:
            done.put(None)

    process = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               stdin=stdin, bufsize=0, env=env)
    try:
        for pipe, output in ((process.stdout, stdout), (process.stderr, stderr)):
            threading.Thread(target=read, args=(pipe, output), daemon=True).start()
        for _ in range(2):
            error = done.get(timeout=max(0, deadline - time.monotonic()))
            if error is not None:
                raise error
        code = process.wait(timeout=max(0, deadline - time.monotonic()))
        return subprocess.CompletedProcess(argv, code, stdout, stderr)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def _missing_evidence(root, stderr):
    """Ignore access warnings only for absolute paths known to be outside the repo."""
    repo = None
    for line in stderr.splitlines():
        if not re.match(rb"(?i)^(?:error:|fatal:|warning: (?:could not open|unable to|cannot |"
                        rb".*detection was skipped))", line):
            continue
        access = re.fullmatch(rb"warning: (?:unable to access|could not open directory) '(.+)': .+", line)
        if not access:
            return True
        path = Path(os.fsdecode(access[1]))
        if not path.is_absolute() or ".." in path.parts:
            return True
        if repo is None:
            # --root can be nested. A linked worktree has a .git file.
            directory = Path(root).resolve()
            repo = next((p for p in (directory, *directory.parents) if (p / ".git").exists()), None)
        if repo is None or path.is_relative_to(repo) or path.resolve().is_relative_to(repo):
            return True
    return False


def _git(root: str, *args: str) -> str:
    return _git_with_input(root, None, *args)


def _git_with_input(root: str, data: str | None, *args: str, index: str | None = None) -> str:
    """Run git plumbing; raise on errors so an incomplete diff cannot pass."""
    phase = _active.get() or _Budget(_COLLECTION_SECONDS)
    cleanup = args[:2] == ("worktree", "remove")
    try:
        # Batch requests come from bounded Git listings. Spool them before launch
        # so writing stdin cannot deadlock against either bounded output pipe.
        with tempfile.TemporaryFile() if data is not None else nullcontext(subprocess.DEVNULL) as stdin:
            if data is not None:
                stdin.write(data.encode("utf-8", "surrogateescape"))
                stdin.seek(0)
            # Keep the limiting deadline identifiable even if the pipe wait times out.
            check_left = check_budget.remaining(float("inf"), cleanup=cleanup)
            timeout = min(_GIT_SECONDS, phase.phase_remaining(), check_left)
            cp = _run_git(
                ["git", "-c", "core.quotepath=false", "-c", "diff.suppressBlankEmpty=false", *args],
                cwd=root, timeout=timeout, budget=phase, stdin=stdin,
                env={**_git_environment(str(root), next((arg for arg in args if not arg.startswith("-")), "")),
                     **({"GIT_INDEX_FILE": index} if index else {})},
            )
            check_budget.remaining(float("inf"), cleanup=cleanup)
    except check_budget.BudgetExceeded:
        raise
    except (queue.Empty, subprocess.TimeoutExpired) as exc:
        if timeout == check_left:
            raise check_budget.BudgetExceeded() from exc
        raise GitError(f"git command exceeded {timeout:g} seconds; split the change and retry") from exc
    except (OSError, ValueError) as exc:
        raise GitError(f"git unavailable: {exc}") from exc
    # Git can report an inaccessible path but still exit successfully.
    if cp.returncode != 0 or _missing_evidence(root, cp.stderr):
        if args[:2] == ("merge-base", "--all") and cp.returncode == 1:
            return ""  # No visible common ancestor. A shallow boundary may hide one.
        detail = cp.stderr.decode("utf-8", errors="replace").strip()
        if args[:2] == ("worktree", "add"):
            detail += ("; worktree creation requires writable Git metadata; "
                       "read-only .git is unsupported for base measurement/staged execution")
        raise GitError(f"git {' '.join(args)} failed: {detail}; check paths and permissions and retry")
    # No universal newline conversion: CRs may belong to NUL-delimited paths.
    return cp.stdout.decode("utf-8", errors="surrogateescape")


def _parse_name_status(out: str) -> list[tuple[str, str, str]]:
    """-> [(status, path, old_path)]; retain C and reject incomplete/unmerged input."""
    if out and not out.endswith("\0"):
        raise ValueError("unterminated Git name-status output")
    if out.count("\0") > 3 * _MAX_FILES:
        raise GitError(f"diff exceeded {_MAX_FILES} files; split the change and retry")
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
        if len(files) > _MAX_FILES:
            raise GitError(f"diff exceeded {_MAX_FILES} files; split the change and retry")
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
    left = right = 0
    for line in out.split("\n"):
        if context is not None and key and not in_hunk and not line.startswith("@@ "):
            raise GitError("incomplete Git patch; stop concurrent writes and retry")
        if context is not None and (left or right) and line.startswith(("diff --git ", "@@ ")):
            raise GitError("incomplete Git hunk; stop concurrent writes and retry")
        if line.startswith("diff --git "):
            old = new = key = None
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
            if context is not None:
                match = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
                if match is None:
                    raise ValueError("invalid Git hunk coordinates")
                left, new_line, right = (int(n or 1) for n in match.groups())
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
                right -= 1
                context[key][0].append(added[key][-1])
                context[key][1].append(new_line)
                new_line += 1
        elif in_hunk and key is not None and line.startswith("-"):
            left -= 1
            removed[key].append(line[1:])
        elif in_hunk and key is not None and line.startswith(" ") and context is not None:
            left -= 1
            right -= 1
            context[key][0].append(line[1:])
            new_line += 1
    if context is not None and (left or right or (out and not out.endswith("\n"))):
        raise GitError("incomplete Git patch; stop concurrent writes and retry")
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
    with git_budget(_COLLECTION_SECONDS) as budget:
        return _collect(root, base_ref, staged, include_untracked, budget)


def _collect(root, base_ref, staged, include_untracked, budget):
    policy, commit, candidate = _commits(root, base_ref)
    cached = ["--cached"] if staged else []
    moves = ["--find-renames", "--find-copies", "--find-copies-harder"]
    status_out = _git(root, "diff", "--name-status", "-z", *moves, *cached, commit, "--")
    statuses = _parse_name_status(status_out)
    # Force raw textual diffing. A changeset-controlled .gitattributes file must not
    # suppress detector input with ``-diff`` or invoke a textconv/external driver.
    # _patch_path strips a/ and b/. Pin both headers so user preferences
    # cannot detach hunks from the paths returned by --name-status.
    patch_options = (
        _FULL_CONTEXT, "--src-prefix=a/", "--dst-prefix=b/",
        "--no-color", "--text", "--no-ext-diff", "--no-textconv",
    )

    def patch(options, context):
        out = _git(root, "diff", *patch_options, *options, *cached, commit, "--")
        if out.count("\ndiff --git ") + out.startswith("diff --git ") < len(statuses):
            raise GitError("incomplete Git patch; stop concurrent writes and retry")
        return _parse_unified(out, context=context)

    context: dict[str, tuple[list[str], list[int]]] = {}
    lines_by_path = patch(moves, context)
    # A C100 patch contains no source lines. A copy introduces all destination
    # content, not just the edits relative to the still-existing source. Diffing
    # without move detection also respects --cached and Git's raw-text safeguards.
    copy_context: dict[str, tuple[list[str], list[int]]] = {}
    copies = (patch(["--no-renames"], copy_context)
              if any(status == "C" for status, _, _ in statuses) else {})
    files: list[DiffFile] = []
    for status, path, old_path in statuses:
        budget.remaining()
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
    untracked = _include_untracked(root, files, budget) if include_untracked else set()
    diff = Diff(files=files, base_ref=base_ref, base_commit=policy,
                comparison_commit=commit, candidate_commit=candidate)
    if policy != commit and files:
        diff.diverged_paths = _diverged_paths(root, diff, cached, untracked)
    return diff


def regular_chunks(path: Path):
    """Never follow a replaced link or block opening a FIFO. Detect short reads."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or _reparse(info):
        raise ValueError(f"expected a regular file: {path}")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        current = os.fstat(fd)
        if not stat.S_ISREG(current.st_mode) or not os.path.samestat(info, current):
            raise ValueError(f"file changed while opening: {path}")
        size = 0
        while chunk := stream.read(65536):
            size += len(chunk)
            if size > info.st_size:
                break
            yield chunk
        if size != info.st_size or os.fstat(fd).st_mtime_ns != info.st_mtime_ns:
            raise ValueError(f"incomplete or changing file: {path}")


def _reparse(info):
    return getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _include_untracked(root: str, files: list[DiffFile], budget: _Budget) -> set[str]:
    """Read non-ignored additions without modifying Git metadata or following links."""
    from .suites import contained

    paths = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if paths and not paths.endswith("\0"):
        raise ValueError("unterminated Git untracked paths")
    if len(files) + paths.count("\0") > _MAX_FILES:
        raise GitError(f"diff exceeded {_MAX_FILES} files; split the change and retry")
    by_path = {file.path: file for file in files}
    names = paths.split("\0")[:-1]
    for path in names:
        target = Path(root) / path
        contained(root, str(Path(path).parent).replace(os.sep, "/"))
        try:
            if stat.S_ISLNK(target.lstat().st_mode):
                content = os.fsencode(os.readlink(target))
                budget.consume(content)
            else:
                content = bytearray()
                for chunk in regular_chunks(target):
                    budget.consume(chunk)
                    content.extend(chunk)
        except check_budget.BudgetExceeded:
            raise
        except (OSError, ValueError) as exc:
            raise GitError(f"cannot read {path}: {exc}; check file type and permissions and retry") from exc
        if content and not content.endswith(b"\n"):
            budget.consume(b"", final_line=True)
        lines = content.decode("utf-8", "surrogateescape").split("\n")
        if lines[-1] == "":
            lines.pop()
        previous = by_path.pop(path, None)
        # A staged deletion can leave an untracked replacement at the same path.
        if previous is not None and previous.status != "D":
            raise ValueError(f"ambiguous tracked/untracked path: {path}")
        before = previous.removed if previous else []
        if before == lines and previous:
            continue
        if len(before) * len(lines) > _MAX_COMPARISONS:
            raise GitError(f"replacement comparison too large: {path}; stage the replacement and retry")
        if not before:
            by_path[path] = DiffFile(path=path, status="M" if previous else "A", added=lines,
                                     is_test=_is_test(path), language=_language(path),
                                     candidate_lines=lines, added_line_numbers=list(range(1, len(lines) + 1)))
            continue
        added, removed, numbers = [], [], []
        matcher = difflib.SequenceMatcher(None, before, lines, autojunk=False)
        for tag, i, j, k, end in matcher.get_opcodes():
            if tag in ("replace", "delete"):
                removed.extend(before[i:j])
            if tag in ("replace", "insert"):
                added.extend(lines[k:end])
                numbers.extend(range(k + 1, end + 1))
        by_path[path] = DiffFile(path=path, status="M", added=added, removed=removed,
                                 is_test=_is_test(path), language=_language(path),
                                 candidate_lines=lines, added_line_numbers=numbers)
    files[:] = by_path.values()
    return set(names)
