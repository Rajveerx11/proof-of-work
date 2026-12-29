"""Run with python -I -S from the candidate root, using this file from the reviewed base."""
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import chdir
from pathlib import Path

# Resolve the installed console script on both Windows and Unix without putting cwd on sys.path.
CLI = """from importlib.metadata import distribution
entry, = distribution('proof-of-work-agent').entry_points.select(
    group='console_scripts', name='proof-of-work')
raise SystemExit(entry.load()())
"""


def git(root, *args, **env):
    return subprocess.check_output(["git", *args], cwd=root, timeout=60,
                                   env={**os.environ, **env}).rstrip(b"\r\n")


def verify(root, commit, tmp):
    if (git(root, "rev-parse", "HEAD") != commit.encode()
            or git(root, "status", "--porcelain", "--untracked-files=normal")):
        raise ValueError(f"expected a clean checkout of {commit}")
    # Do not trust the checkout's cached stat data, assume-unchanged or skip-worktree bits.
    with tempfile.TemporaryDirectory(dir=tmp) as directory:
        index = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
        git(root, "read-tree", commit, **index)
        # A PR's .gitignore cannot authorize extra inputs. Allow local build and test outputs.
        extra = git(root, "ls-files", "--others", "--directory", "--no-empty-directory",
                    "--exclude=/.venv/", "--exclude=/.pytest_cache/", "--exclude=/.ruff_cache/",
                    "--exclude=__pycache__/", "--exclude=/dist/", "--exclude=/.proofofwork/log.*",
                    **index)
        if extra or git(root, "diff", "--name-only", "--no-ext-diff", commit, "--", **index):
            raise ValueError(f"expected a clean checkout of {commit}")
        # Detect a write followed by restoring the original bytes between checks.
        paths = git(root, "ls-files", "-z", **index)
        if not paths.endswith(b"\0"):
            raise ValueError("missing or truncated tracked file list")
        stats = [(root / os.fsdecode(path)).lstat() for path in paths[:-1].split(b"\0")]
        return [(s.st_ino, s.st_mtime_ns, s.st_ctime_ns) for s in stats]


def install(root, env):
    subprocess.run(["uv", "sync", "--no-config", "--no-cache", "--locked", "--no-editable",
                    "--extra", "dev", "--python", sys.executable, "--no-python-downloads"],
                   cwd=root, env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(env)}, check=True)
    return env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def verdict(run, base, head):
    try:
        data = json.loads(run.stdout)
    except (ValueError, RecursionError) as exc:
        raise ValueError("missing or malformed CLI evidence") from exc
    if run.returncode == 3:
        raise ValueError(data.get("tool_error") or "incomplete CLI evidence")
    passed = run.returncode == 0
    expected = {"schema_version": 1, "base_commit": base, "policy_commit": base,
                "comparison_commit": base, "candidate_commit": head, "tool_error": "",
                "coverage_policy": "required", "integrity_policy": "strict",
                "execution_mode": "trusted-local"}
    tests = data["tests"]
    if (run.returncode not in (0, 1) or data["passed"] is not passed
            or any(data[k] != v for k, v in expected.items())
            or not data["entry_hash"] or not data["reasons"] or not tests["framework"]
            or tests["ran"] is not True or type(tests["passed"]) is not bool):
        raise ValueError(f"incomplete or inconsistent CLI evidence: {data.get('reasons')}")
    if passed and (not tests["passed"] or data["coverage_status"] != "verified"
                   or data["coverage_baseline_source"] not in (base, "measured:" + base)
                   or not all(type(n) in (int, float) and 0 <= n <= 100
                              for n in (tests["coverage"], data["coverage_baseline"]))):
        raise ValueError("missing required test or coverage evidence")
    print(json.dumps(data, indent=2))
    return run.returncode


def main(mode, base, head):
    if mode not in ("protected", "candidate") or not all(
            re.fullmatch("[0-9a-f]{40}", sha) for sha in (base, head)):
        raise ValueError("supply mode and full base and candidate commit IDs")
    for key in list(os.environ):
        if key.startswith(("PYTHON", "PIP_", "UV_", "GIT_", "GITHUB_", "VIRTUAL_ENV",
                           "COVERAGE_", "PYTEST_")) and key != "UV_OFFLINE":
            del os.environ[key]
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", PIP_CONFIG_FILE=os.devnull)
    root = Path.cwd()
    reviewed = Path(__file__).resolve().parents[1]
    # Keep the candidate out of executable lookup, including the Windows current directory.
    os.environ["PATH"] = os.pathsep.join(
        p for p in os.get_exec_path() if os.path.isabs(p) and not Path(p).resolve().is_relative_to(root))
    with tempfile.TemporaryDirectory(prefix="protected-gate-") as directory, chdir(directory):
        tmp = Path(directory).resolve()
        if reviewed.is_relative_to(root) or tmp.is_relative_to(root):
            raise ValueError("place the reviewed checkout and temporary directory outside the candidate")
        source = verify(reviewed, base, tmp)
        initial = verify(root, head, tmp)
        tree = git(root, "rev-parse", f"{head}^{{tree}}").decode("ascii")
        if not re.fullmatch("[0-9a-f]{40}", tree):
            raise ValueError("missing candidate tree ID")
        if git(root, "merge-base", base, head).decode() != base:
            raise ValueError("merge the reviewed base into the candidate first")
        protected = mode == "protected"
        print(f"{mode} engine={base if protected else head} candidate={head} tree={tree}", flush=True)
        python = install(root, tmp / "tests")
        if verify(reviewed, base, tmp) != source:
            raise ValueError("reviewed checkout changed during installation")
        engine = install(reviewed, Path(tempfile.mkdtemp(dir=tmp)) / "engine") if protected else python
        if verify(root, head, tmp) != initial:
            raise ValueError("candidate tree changed during installation")
        run = subprocess.run(
            [engine, "-I", "-c", CLI, "check", "--root", root, "--base", base,
             "--test-python", python, "--measure-base-coverage", "--coverage-policy", "required",
             "--integrity-policy", "strict", "--db", tmp / "gate.db", "--json"],
            cwd=tmp, stdout=subprocess.PIPE, check=False)
        if verify(root, head, tmp) != initial:
            raise ValueError("candidate tree changed")
        if verify(reviewed, base, tmp) != source:
            raise ValueError("reviewed checkout changed during testing")
        return verdict(run, base, head)


if __name__ == "__main__":
    try:
        raise SystemExit(main(*sys.argv[1:]))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        print(f"Gate evidence unavailable ({exc}). Check the locked installs and rerun "
              "from a clean checkout of the proposed merge.", file=sys.stderr)
        raise SystemExit(3)
