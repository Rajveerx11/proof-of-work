"""Git pre-commit hook installer. The hook runs the gate on staged changes and
blocks the commit on a nonzero exit."""
from __future__ import annotations

import os
import tempfile
from itertools import count
from pathlib import Path

from ..core.gitdiff import _git

HOOK_BODY = """#!/bin/sh
# Proof-of-Work pre-commit gate — blocks the commit if the work doesn't check out.
exec proof-of-work check --staged
"""


def install(root: str = ".") -> str:
    """Write the pre-commit hook where Git looks for it; back up another hook first. Returns the path."""
    base = Path(root).resolve()

    def ask(option: str) -> Path:
        return (base / _git(str(base), "rev-parse", option).rstrip("\r\n")).resolve()

    # Linked worktrees share the hooks of the main one, and core.hooksPath can move them.
    hooks = (base / _git(str(base), "rev-parse", "--git-path", "hooks").rstrip("\r\n")).resolve()
    if not any(hooks.is_relative_to(owned) for owned in (ask("--git-common-dir"), ask("--show-toplevel"))):
        raise ValueError(f"core.hooksPath points to {hooks}, outside this repository, so other repositories may "
                         "use it. Add `proof-of-work check --staged` to a hook there yourself")
    path = hooks / "pre-commit"
    try:
        same = path.is_file() and not path.is_symlink() and path.read_bytes() == HOOK_BODY.encode()
    except OSError:  # a hook can be executable without being readable
        same = False
    if same:
        path.chmod(0o755)  # Git skips a hook that is not executable
        return str(path)
    hooks.mkdir(parents=True, exist_ok=True)
    # Finish the new hook first, so that a failure cannot leave the repository without any.
    descriptor, name = tempfile.mkstemp(prefix="pre-commit.", dir=hooks)
    new, backup = Path(name), None
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as f:
            f.write(HOOK_BODY)
        new.chmod(0o755)
        if path.exists() or path.is_symlink():  # keep every earlier hook
            names = (path.with_name("pre-commit.bak" + (f".{n}" if n else "")) for n in count())
            backup = path.rename(next(name for name in names if not (name.exists() or name.is_symlink())))
        new.replace(path)
    except OSError:
        if backup:
            backup.rename(path)
        raise
    finally:
        new.unlink(missing_ok=True)
    return str(path)
