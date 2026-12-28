import os
import subprocess


def test_commits_do_not_start_background_maintenance(tmp_path):
    log = tmp_path / "trace.log"
    env = {**os.environ, "GIT_TRACE": str(log)}
    for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                  "commit", "-q", "--allow-empty", "-m", "fixture"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, env=env)
    trace = log.read_text(encoding="utf-8")
    assert "commit" in trace and "maintenance run" not in trace and "gc --auto" not in trace
