import os
import subprocess
import sys
from pathlib import Path

from proofofwork.eval.gate import _git


def test_commits_do_not_start_background_maintenance(tmp_path):
    log = tmp_path / "trace.log"
    env = {**os.environ, "GIT_TRACE": str(log)}
    for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                  "commit", "-q", "--allow-empty", "-m", "fixture"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, env=env)
    trace = log.read_text(encoding="utf-8")
    assert "commit" in trace and "maintenance run" not in trace and "gc --auto" not in trace


def test_push_does_not_start_maintenance_in_the_remote(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "-C", str(remote), "config", "maintenance.auto", "false"], check=True)
    subprocess.run(["git", "init", "-q", "repo"], cwd=tmp_path, check=True)
    log = tmp_path / "trace.log"
    env = {**os.environ, "GIT_TRACE": str(log)}
    for args in (["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty",
                  "-m", "fixture"], ["push", "-q", str(remote), "HEAD:main"]):
        subprocess.run(["git", *args], cwd=tmp_path / "repo", check=True, env=env)
    trace = log.read_text(encoding="utf-8")
    assert "receive-pack" in trace and "maintenance run" not in trace and "gc --auto" not in trace


def test_existing_git_settings_stay(tmp_path):
    env = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "kept"}
    code = ("import runpy, subprocess, sys; runpy.run_path(sys.argv[1]); "
            "[print(subprocess.check_output(['git', 'config', key], text=True).strip()) "
            "for key in ('user.name', 'maintenance.auto')]")
    root = Path(__file__).parents[1]
    done = subprocess.run([sys.executable, "-c", code, str(root / "conftest.py")], env=env, cwd=tmp_path,
                          capture_output=True, text=True, check=True)
    assert done.stdout.split() == ["kept", "false"]


def test_eval_workspace_does_not_start_background_maintenance(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "--get", "maintenance.auto", "false")  # fails when it is not set
