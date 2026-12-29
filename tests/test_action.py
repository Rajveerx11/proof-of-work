import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


def test_composite_action_installs_the_checked_out_action_source():
    action_path = Path(__file__).parents[1] / "proofofwork" / "interfaces" / "action.yml"
    action = yaml.safe_load(action_path.read_text(encoding="utf-8"))
    install = next(
        step
        for step in action["runs"]["steps"]
        if step.get("name") == "Install proof-of-work"
    )

    assert install["env"]["ACTION_ROOT"] == "${{ github.action_path }}/../.."
    assert '-I -m pip install --quiet --disable-pip-version-check "$ACTION_ROOT"' in install["run"]
    # Neither the project's checkout nor its interpreter takes part in installing the gate.
    assert install["env"]["GATE_PYTHON"] == "${{ steps.python.outputs.python-path }}"
    setup = next(step for step in action["runs"]["steps"] if step.get("id") == "python")
    assert setup["with"]["update-environment"] is False


def test_composite_action_uses_verified_event_base_not_shallow_checkout_history():
    action_path = Path(__file__).parents[1] / "proofofwork" / "interfaces" / "action.yml"
    action = yaml.safe_load(action_path.read_text(encoding="utf-8"))
    gate = next(step for step in action["runs"]["steps"] if step.get("name") == "Run gate")
    run = gate["run"]

    assert gate["env"]["PR_BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert gate["env"]["PUSH_BASE_SHA"] == "${{ github.event.before }}"
    assert 'pull_request) base="$PR_BASE_SHA"' in run
    assert 'push) base="$PUSH_BASE_SHA"' in run
    assert '*) echo "Unsupported event:' in run
    assert '[[ ! "$base" =~ ^[0-9a-fA-F]{40}$ ]] || [[ "$base" =~ ^0+$ ]]' in run
    assert 'git rev-parse --is-shallow-repository' in run
    assert 'git fetch --no-tags --unshallow origin "$base" "$head"' in run
    assert 'git fetch --no-tags origin "$base"' in run
    assert "--depth=1" not in run
    assert 'git cat-file -e "$base^{commit}"' in run
    assert '"$GATE" -I -m proofofwork check --base "$base"' in run
    assert 'HEAD~1' not in run
    assert 'origin/$' not in run


# Windows' System32 bash shim may exist without any WSL distribution. The Action
# uses Git Bash on Windows runners, so exercise that same executable explicitly.
_BASH = shutil.which("bash")
if os.name == "nt" and (git := shutil.which("git")):
    git_bash = Path(git).resolve().parent.parent / "bin" / "bash.exe"
    if git_bash.is_file():
        _BASH = str(git_bash)


def _action():
    path = Path(__file__).parents[1] / "proofofwork" / "interfaces" / "action.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _run_gate(**values):
    """Run the Action's own script. Git succeeds and the CLI prints the arguments it was given."""
    assert _BASH is not None, (
        "Action integration requires Bash: install bash on Linux/macOS or Git for Windows."
    )
    script = next(step for step in _action()["runs"]["steps"] if step.get("name") == "Run gate")["run"]
    prefix = 'git() { return 0; }; proof-of-work() { printf "ARG:%s\\n" "$@"; };\n'
    # Assign in-shell as Windows bash may be WSL and not inherit Windows env vars.
    values = {"GITHUB_EVENT_NAME": "pull_request", "PR_BASE_SHA": "a" * 40, "BASE": "", "GATE": "proof-of-work",
              "PROJECT_PYTHON": Path(sys.executable).as_posix(), "MUTATION": "false",
              "COVERAGE_POLICY": "test-only", "INTEGRITY_POLICY": "strict", **values}
    config = "".join(f"{name}={shlex.quote(value)}\n" for name, value in values.items())
    return subprocess.run([_BASH, "-s"], input=(prefix + config + script).encode("utf-8"),
                          capture_output=True, check=False)


@pytest.mark.parametrize("values,base", [
    ({}, "a"), ({"GITHUB_EVENT_NAME": "merge_group", "QUEUE_BASE_SHA": "b" * 40}, "b"),
    ({"GITHUB_EVENT_NAME": "push", "PUSH_BASE_SHA": "c" * 40}, "c"),
    ({"GITHUB_EVENT_NAME": "workflow_dispatch", "BASE": "d" * 40}, "d"), ({"BASE": "e" * 40}, "e"),
    ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, None), ({"BASE": "main"}, None),
    ({"GITHUB_EVENT_NAME": "push", "PUSH_BASE_SHA": "0" * 40}, None),
])
def test_action_base_commit(values, base):
    result = _run_gate(**values)
    if base is None:
        assert result.returncode in (1, 3) and b"ARG:" not in result.stdout
    else:
        assert result.returncode == 0 and f"ARG:--base\nARG:{base * 40}\n".encode() in result.stdout


def test_action_tests_with_the_projects_python():
    assert b"ARG:--test-python\n" in _run_gate().stdout
    # A project without Python has nothing to pass. A path that the workflow names must work.
    absent = _run_gate(PROJECT_PYTHON="python", PATH="/nowhere")
    assert absent.returncode == 0 and b"--test-python" not in absent.stdout
    wrong = _run_gate(PROJECT_PYTHON=".venv/bin/missing")
    assert wrong.returncode == 3 and b"ARG:" not in wrong.stdout and b".venv/bin/missing" in wrong.stderr


@pytest.mark.parametrize("policy,expected_code,expected_flag", [
    ("strict", 0, True), ("advisory", 0, False), ("invalid", 1, False),
    ("strict; echo injected", 1, False),
])
def test_action_strict_policy_fixture(policy, expected_code, expected_flag):
    action = _action()
    assert action["inputs"]["integrity-policy"]["default"] == "strict"
    gate = next(step for step in action["runs"]["steps"] if step.get("name") == "Run gate")
    assert gate["env"]["INTEGRITY_POLICY"] == "${{ inputs.integrity-policy }}"
    result = _run_gate(INTEGRITY_POLICY=policy)
    assert result.returncode == expected_code
    assert (b"ARG:strict\n" in result.stdout) == expected_flag
    if expected_code:
        assert b"ARG:" not in result.stdout
        assert b"Invalid integrity policy" in result.stderr


@pytest.mark.parametrize("setting, expected_code, expected_flag", [
    ("true", 0, False), ("false", 0, True), ("no", 1, False), ("false; echo injected", 1, False),
])
def test_action_replay_input(setting, expected_code, expected_flag):
    action = _action()
    assert action["inputs"]["replay"]["default"] == "true"
    gate = next(step for step in action["runs"]["steps"] if step.get("name") == "Run gate")
    assert gate["env"]["REPLAY"] == "${{ inputs.replay }}"
    result = _run_gate(REPLAY=setting)
    assert result.returncode == expected_code, result.stderr
    assert (b"ARG:--no-replay\n" in result.stdout) == expected_flag
    assert (b"Invalid replay input" in result.stderr) == bool(expected_code)


def test_release_attaches_evidence_matching_the_release_tag():
    workflow_path = Path(__file__).parents[1] / ".github" / "workflows" / "release.yml"
    workflow = workflow_path.read_text(encoding="utf-8")

    assert "reports/v0.2.0" not in workflow
    assert '"reports/${GITHUB_REF_NAME}/README.md"' in workflow
    assert '"reports/${GITHUB_REF_NAME}/index.html"' in workflow
    assert '"reports/${GITHUB_REF_NAME}/results.json"' in workflow
    validation = workflow.index("Verify matching release evidence")
    publication = workflow.index("Publish to PyPI")
    assert validation < publication
    assert 'test -s "reports/${GITHUB_REF_NAME}/README.md"' in workflow
    assert 'test -s "reports/${GITHUB_REF_NAME}/index.html"' in workflow
    assert 'test -s "reports/${GITHUB_REF_NAME}/results.json"' in workflow


def test_release_waits_for_supported_ci_and_reuses_its_distributions():
    root = Path(__file__).parents[1]
    workflows = root / ".github" / "workflows"
    release = yaml.safe_load((workflows / "release.yml").read_text(encoding="utf-8"))["jobs"]
    ci = yaml.safe_load((workflows / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert release["test"]["uses"] == "./.github/workflows/ci.yml"
    assert {"test", "release-metadata"} <= set(release["publish"]["needs"])
    assert release["release-metadata"]["needs"] == "test"
    checks = [step.get("run", "") for step in release["release-metadata"]["steps"]]
    assert any("scripts/release_evidence.py publish" in check for check in checks)
    assert release["github-release"]["needs"] == "publish"
    assert {"ubuntu-latest", "windows-latest"} <= set(ci["test"]["strategy"]["matrix"]["os"])
    assert {"3.11", "3.12", "3.13", "3.14"} <= set(ci["test"]["strategy"]["matrix"]["python"])
    assert any("integration/test_js_coverage.py" in step.get("run", "")
               for step in ci["real-js-coverage"]["steps"])
    steps = ci["package"]["steps"]
    smoke = next(i for i, step in enumerate(steps)
                 if "smoke-wheel.sh" in step.get("run", ""))
    upload = next(i for i, step in enumerate(steps)
                  if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert smoke < upload
    assert "release_evidence.py verify" in steps[upload - 1]["run"]
    assert ci["package"]["env"]["SOURCE_DATE_EPOCH"] in (root / "scripts/release_evidence.py").read_text(encoding="utf-8")
    artifact = steps[upload]["with"]["name"]
    for job in ("publish", "github-release"):
        download = next(step for step in release[job]["steps"]
                        if step.get("uses", "").startswith("actions/download-artifact@"))
        assert download["with"]["name"] == artifact


@pytest.mark.parametrize("state", ["complete", "missing", "empty"])
@pytest.mark.parametrize("filename", ["README.md", "index.html", "results.json"])
def test_release_evidence_script_rejects_missing_or_empty_files(tmp_path, state, filename):
    assert _BASH is not None
    workflow_path = Path(__file__).parents[1] / ".github" / "workflows" / "release.yml"
    jobs = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))["jobs"]
    step = next(step for step in jobs["release-metadata"]["steps"]
                if step.get("name") == "Verify matching release evidence")
    evidence = tmp_path / "reports" / "v0.2.0"
    evidence.mkdir(parents=True)
    for name in ("README.md", "index.html", "results.json"):
        (evidence / name).write_text("evidence", encoding="utf-8")
    if state == "missing":
        (evidence / filename).unlink()
    elif state == "empty":
        (evidence / filename).write_text("", encoding="utf-8")
    # Match the runner's fail-fast shell; assign the tag inside Bash for Windows.
    result = subprocess.run(
        [_BASH, "-e", "-s"], cwd=tmp_path,
        input=('GITHUB_REF_NAME=v0.2.0\n' + step["run"]).encode("utf-8"),
        capture_output=True, check=False,
    )
    assert (result.returncode == 0) == (state == "complete")
