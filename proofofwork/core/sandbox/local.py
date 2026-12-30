"""Local subprocess sandbox — the v1 isolation driver.

ponytail: subprocess is v1 isolation. Run from the committed tree, it isolates the
suite against uncommitted tampering (the agent can't reach outside argv/cwd/env here).
Docker/microVM is the v2 driver behind this same `Sandbox` Protocol — swap via get_sandbox.
"""
from __future__ import annotations

import os
import subprocess

from . import RunOutput

# Git exports these to hooks. They point at the repository that is being committed to, whatever directory a
# command runs in, so a test that runs `git commit` in its own repository would commit to that one instead.
_REPOSITORY_VARIABLES = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH",
    "GIT_IMPLICIT_WORK_TREE", "GIT_INTERNAL_SUPER_PREFIX", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE"})


class LocalSandbox:
    name = "local"

    def run(self, cmd: list[str], cwd: str, env: dict | None = None,
            timeout: int = 600) -> RunOutput:
        inherited = {name: value for name, value in os.environ.items() if name not in _REPOSITORY_VARIABLES}
        full_env = {**inherited, **(env or {})}
        try:
            p = subprocess.run(
                cmd, cwd=cwd, env=full_env, timeout=timeout,
                capture_output=True, text=True, check=False,
            )
            return RunOutput(code=p.returncode, stdout=p.stdout, stderr=p.stderr)
        except subprocess.TimeoutExpired as e:
            return RunOutput(
                code=124,
                stdout=e.stdout or "",
                stderr=e.stderr or "",
                timed_out=True,
            )
