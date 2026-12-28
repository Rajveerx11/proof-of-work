"""The push guard, exercised through real pushes so Git supplies the hook input and shell."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

GUARD = Path(__file__).parents[1] / "scripts" / "pre-push"


@pytest.fixture
def push(tmp_path):
    """Return a function that pushes from a guarded clone and reports whether Git accepted it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "ALLOW_MAIN_PUSH"}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT="1",
               GIT_CONFIG_KEY_0="maintenance.auto", GIT_CONFIG_VALUE_0="false")
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"

    def git(*args, **extra):
        return subprocess.run(["git", *args], cwd=repo, env={**env, **extra}, capture_output=True,
                              text=True, timeout=60, check=False)

    repo.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=env, check=True, timeout=60)
    # A push does not pass GIT_CONFIG_COUNT on to the receiving side.
    subprocess.run(["git", "-C", str(remote), "config", "maintenance.auto", "false"], env=env, check=True, timeout=60)
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.invalid"),
                 ("config", "user.name", "t"), ("remote", "add", "origin", str(remote)),
                 ("commit", "-q", "--allow-empty", "-m", "shared agent guide"),
                 ("push", "-q", "origin", "main")):
        done = git(*args)
        assert done.returncode == 0, done.stderr
    hook = repo / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(GUARD.read_bytes().replace(b"\r\n", b"\n"))
    hook.chmod(0o755)
    assert git("commit", "-q", "--allow-empty", "-m", "new work").returncode == 0
    return lambda *refs, **extra: git("push", "origin", *refs, **extra)


@pytest.mark.parametrize("refs", [
    ["main"],
    ["HEAD:refs/heads/main"],
    ["HEAD^{/new work}:refs/heads/main"],  # a revision may contain spaces
    ["HEAD:refs/heads/topic", "HEAD:refs/heads/main"],
    ["HEAD:refs/heads/main", "HEAD:refs/heads/topic"],
    [":refs/heads/main"],
])
def test_push_to_main_is_blocked(push, refs):
    done = push(*refs)
    assert done.returncode != 0
    assert "Blocked: push a branch" in done.stderr


@pytest.mark.parametrize("refs", [
    ["HEAD:refs/heads/topic"],
    ["HEAD^{/new work}:refs/heads/topic"],
    ["HEAD:refs/heads/feature/main"],
    ["HEAD:refs/tags/main"],
])
def test_other_pushes_are_allowed(push, refs):
    done = push(*refs)
    assert done.returncode == 0, done.stderr


def test_owner_can_override(push):
    done = push("main", ALLOW_MAIN_PUSH="1")
    assert done.returncode == 0, done.stderr


def test_a_push_does_not_start_maintenance_in_the_remote(push, tmp_path):
    log = tmp_path / "trace.log"
    done = push("HEAD:refs/heads/topic", GIT_TRACE=str(log))
    assert done.returncode == 0, done.stderr
    trace = log.read_text(encoding="utf-8")
    assert "receive-pack" in trace and "maintenance run" not in trace and "gc --auto" not in trace
