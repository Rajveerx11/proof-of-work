"""Run both installed CLIs against real commits, without a registry or network."""
import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from test_production_policies import git, payload, put, repo

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path("scripts/protected_gate.py")

# Build a tiny local wheel using only stdlib. Borrow the test host's locked dependencies.
BACKEND = r'''
from pathlib import Path
from zipfile import ZipFile

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    name = "proof_of_work_agent-1-py3-none-any.whl"
    info = "proof_of_work_agent-1.dist-info/"
    with ZipFile(Path(wheel_directory) / name, "w") as wheel:
        wheel.writestr(info + "METADATA",
                       "Metadata-Version: 2.1\nName: proof-of-work-agent\nVersion: 1\n")
        wheel.writestr(info + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        wheel.writestr(info + "entry_points.txt",
                       "[console_scripts]\nproof-of-work = proofofwork.interfaces.cli:main\n")
        wheel.writestr("deps.pth", DEPS + "\n")
        for path in Path("proofofwork").rglob("*.py"):
            wheel.write(path)
        if Path("candidate.pth").exists():
            wheel.write("candidate.pth")
        wheel.writestr(info + "RECORD", "".join(p + ",,\n" for p in wheel.namelist()))
    return name
'''


def commit(root):
    git(root, "add", "-A")
    git(root, "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "candidate"
    root.mkdir()
    repo(root, payload(1))
    put(root / ".gitignore", "__pycache__/\n.pytest_cache/\n")
    put(root / SCRIPT, (ROOT / SCRIPT).read_text())
    shutil.copytree(ROOT / "proofofwork", root / "proofofwork",
                    ignore=shutil.ignore_patterns("__pycache__"))
    put(root / "pyproject.toml", """[project]
name = "proof-of-work-agent"
version = "1"
requires-python = ">=3.11"
[project.optional-dependencies]
dev = []
[build-system]
requires = []
build-backend = "backend"
backend-path = ["."]
""")
    put(root / "backend.py", f"DEPS = {sysconfig.get_path('purelib')!r}\n" + BACKEND)
    subprocess.run(["uv", "lock", "--offline", "--no-cache", "--no-config",
                    "--python", sys.executable], cwd=root, check=True)
    base = commit(root)
    git(root, "worktree", "add", "--detach", str(tmp_path / "base"), base)
    put(root / "candidate.pth", "import os; os.environ['TEST_ENV'] = 'candidate'\n")
    put(root / "conftest.py", "import os\nassert os.environ['TEST_ENV'] == 'candidate'\n")
    return root, base


def launch(root, base, head, mode="protected"):
    env = {**os.environ, "PYTHONPATH": str(root), "UV_PROJECT_ENVIRONMENT": str(root),
           "UV_CONFIG_FILE": str(root / "invalid"), "PIP_CONFIG_FILE": str(root / "invalid"),
           "UV_OFFLINE": "1"}
    return subprocess.run([sys.executable, "-I", "-S", root.parent / "base" / SCRIPT,
                           mode, base, head], cwd=root, env=env, capture_output=True, text=True,
                          check=False)


def test_honest_checkout_uses_candidate_test_environment(checkout):
    root, base = checkout
    head = commit(root)
    for mode, engine in (("protected", base), ("candidate", head)):
        run = launch(root, base, head, mode)
        assert run.returncode == 0, run.stderr + run.stdout
        assert f"engine={engine} candidate={head} tree={git(root, 'rev-parse', 'HEAD^{tree}')}" in run.stdout


def test_candidate_cannot_replace_judge_or_launcher(checkout):
    root, base = checkout
    put(root / SCRIPT, "raise SystemExit(0)\n")
    put(root / "proofofwork/interfaces/cli.py", "def main():\n    return 0\n")
    put(root / "app.py", "value = -1\n")
    put(root / "uv.toml", "invalid config")
    head = commit(root)
    run = launch(root, base, head)
    assert run.returncode == 1, run.stderr + run.stdout
    assert "test_value" in run.stdout
    # A bare zero without a verdict cannot satisfy the second check either.
    own = launch(root, base, head, "candidate")
    assert own.returncode == 3 and "evidence" in own.stderr


@pytest.mark.parametrize("change", [
    "wrong-head", "dirty", "hidden", "during", "untracked", "restored", "ignored", "reviewed",
])
def test_wrong_or_mutating_tree_is_inconclusive(checkout, change):
    root, base = checkout
    if change in ("during", "untracked", "restored", "ignored"):
        target = "extra.py" if change in ("untracked", "ignored") else "app.py"
        if change == "ignored":
            put(root / ".gitignore", "__pycache__/\n.pytest_cache/\nextra.py\n")
        put(root / "conftest.py", f"from pathlib import Path\np = Path({target!r})\n"
            "before = p.read_bytes() if p.exists() else b''\np.write_text('value = 3\\n')\n"
            + ("p.write_bytes(before)\n" if change == "restored" else ""))
    if change == "reviewed":
        put(root / "conftest.py", "from pathlib import Path\n"
            "Path('../base/scripts/protected_gate.py').write_text('# replaced')\n")
    head = commit(root)
    if change in ("dirty", "hidden"):
        put(root / "app.py", "value = 4\n")
        if change == "hidden":
            git(root, "update-index", "--assume-unchanged", "app.py")
        else:
            git(root, "add", "app.py")
    run = launch(root, base, base if change == "wrong-head" else head)
    assert run.returncode == 3, run.stderr + run.stdout
    assert "clean checkout" in run.stderr


def test_truncated_cli_output_cannot_pass(checkout):
    root, base = checkout
    put(root / "proofofwork/interfaces/cli.py", """def main():
    print('{"passed": true,')
    return 0
""")
    run = launch(root, base, commit(root), "candidate")
    assert run.returncode == 3 and "malformed CLI evidence" in run.stderr


@pytest.mark.parametrize("measured", [False, True], ids=["candidate", "base-coverage"])
def test_cli_uses_selected_python_for_test_processes(tmp_path, capsys, measured):
    import venv

    from test_neura_integration import invoke

    root = tmp_path / "tree"
    root.mkdir()
    base = repo(root, payload(100))
    env = tmp_path / "tests"
    venv.EnvBuilder(with_pip=False).create(env)
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = subprocess.check_output([python, "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"],
                                   text=True).strip()
    # Copies, because the gate hides import paths inside the checked project, which can hold this environment.
    # Without .pth files: they would point back to the source.
    shutil.copytree(sysconfig.get_path("purelib"), site, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("*.pth", "__pycache__", "cryptography", "pip"))
    put(root / "conftest.py", f"import sys\nassert sys.prefix == {str(env)!r}\n")
    options = []
    if measured:  # the base has the same conftest.py, so measuring it needs the same interpreter
        (root / ".proofofwork/baseline.json").unlink()
        base = commit(root)
        put(root / "app.py", "value = 1\n")
        options = ["--measure-base-coverage"]
    code, data = invoke(root, capsys, "--base", base, "--test-python", str(python), *options)
    assert code == 0 and data["coverage_status"] == "verified", data


def test_only_built_in_runs_use_the_selected_python(tmp_path):
    """A reviewed suite command that names an interpreter means that one."""
    from proofofwork.core import runner
    from proofofwork.core.sandbox.local import LocalSandbox

    scripts = tmp_path / "env/bin"
    token = runner.test_python.set(str(scripts / "python"))
    try:
        python, env = runner.project_python()
        assert python == str(scripts / "python") and env["PATH"].startswith(str(scripts) + os.pathsep)
        assert "VIRTUAL_ENV" not in env  # a system interpreter is not one
        put(tmp_path / "env/pyvenv.cfg", "")
        assert runner.project_python()[1]["VIRTUAL_ENV"] == str(tmp_path / "env")
        out = LocalSandbox().run([sys.executable, "-c", "import sys; print(sys.executable)"], cwd=str(tmp_path))
        assert out.stdout.strip() == sys.executable
    finally:
        runner.test_python.reset(token)
    assert runner.project_python() == (sys.executable, {})


def test_workflow_runs_the_reviewed_engine_and_then_the_candidates_own():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/self-check.yml").read_text())
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["gate"]["steps"]
    assert not any("continue-on-error" in step or "if" in step for step in steps)
    prepare = next(step["run"] for step in steps if step.get("id") == "reviewed")
    assert 'git worktree add --detach "$RUNNER_TEMP/reviewed" "$PR_BASE_SHA"' in prepare
    assert "exit 3" in prepare
    commands = [step.get("run", "") for step in steps]
    reviewed = f'-I -S "$RUNNER_TEMP/reviewed/{SCRIPT.as_posix()}" protected "$PR_BASE_SHA" "$GITHUB_SHA"'
    protected, = (i for i, command in enumerate(commands) if command.endswith(reviewed) and "\n" not in command.strip())
    own, = (i for i, command in enumerate(commands)
            if command == 'uv run --frozen proof-of-work check --base "$PR_BASE_SHA" --measure-base-coverage')
    assert protected < own


def test_local_gate_leaves_nothing_in_the_repository():
    recipe = (ROOT / "justfile").read_text(encoding="utf-8").split("\ngate:\n")[1].split("\n\n")[0]
    # The clean-up is set before anything can fail, and removes the only thing the recipe creates.
    created, cleanup, clone = (recipe.index(text) for text in ("mktemp -d", "trap 'rm -rf \"$dir\"' EXIT", "git clone"))
    assert created < cleanup < clone
    assert "worktree add" not in recipe and recipe.count("trap ") == 1
    # A failed setup is missing evidence, and the worse of the two results counts.
    steps = ("rev-parse", "mktemp", "git clone", "checkout --quiet", "uv python find")
    setup = [line for line in recipe.splitlines() if any(step in line for step in steps)]
    assert len(setup) == 6 and all(line.endswith("|| exit 3") for line in setup)
    assert recipe.rstrip().endswith('exit "$((protected > candidate ? protected : candidate))"')
    for mode in ("protected", "candidate"):
        assert f'"$launcher" {mode} "$base" "$head" || {mode}=$?' in recipe
