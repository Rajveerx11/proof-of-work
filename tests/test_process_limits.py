"""Trusted-local commands and the shared check deadline."""
import json
import os
import queue
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from proofofwork import engine, log
from proofofwork.core import gitdiff, runner
from proofofwork.core.cancel import interrupt_guard
from proofofwork.core.sandbox.local import LocalSandbox
from proofofwork.interfaces.cli import main
from tests.test_production_policies import git, repo, result


def test_bounded_binary_tails_on_both_pipes(tmp_path):
    command = [sys.executable, "-c", r"""
import sys
for stream in (sys.stdout, sys.stderr):
    stream.buffer.write(b'begin' + b'x' * 2000000 + b'\xffend')
"""]
    out = LocalSandbox().run(command, str(tmp_path))
    assert out.code == 0
    for tail in (out.stdout, out.stderr):
        assert len(tail) <= 65536
        assert tail.endswith("x\ufffdend") and "begin" not in tail


@pytest.mark.parametrize("mode", ["finished", "timeout", "interrupt"])
def test_descendant_holding_pipes_is_stopped(tmp_path, monkeypatch, mode):
    # A live descendant holds an OS lock even if the reader stops waiting for EOF.
    (tmp_path / "child.py").write_text("""
import sqlite3, time
from pathlib import Path
db = sqlite3.connect('child.db')
db.execute('BEGIN IMMEDIATE')
Path('ready').touch()
time.sleep(8)
""")
    (tmp_path / "parent.py").write_text(r"""
import subprocess, sys, time
from pathlib import Path
subprocess.Popen([sys.executable, 'child.py'])
while not Path('ready').exists():
    time.sleep(0.01)
print('started', flush=True)
if sys.argv[1] != 'finished':
    time.sleep(8)
""")
    command = [sys.executable, "parent.py", mode]
    started = time.monotonic()
    if mode == "interrupt":
        original = subprocess.Popen.wait

        def interrupt(process, *args, **kwargs):
            monkeypatch.setattr(subprocess.Popen, "wait", original)
            while not (tmp_path / "ready").exists() and time.monotonic() - started < 4:
                time.sleep(0.01)
            raise KeyboardInterrupt

        monkeypatch.setattr(subprocess.Popen, "wait", interrupt)
        with pytest.raises(KeyboardInterrupt):
            LocalSandbox().run(command, str(tmp_path), timeout=5)
    else:
        out = LocalSandbox().run(command, str(tmp_path), timeout=2)
        assert out.timed_out == (mode == "timeout")
        assert out.code == (124 if out.timed_out else 0)
        assert "started" in out.stdout
    assert time.monotonic() - started < 5
    assert (tmp_path / "ready").exists()
    db = sqlite3.connect(tmp_path / "child.db", timeout=0.5)
    try:
        db.execute("BEGIN IMMEDIATE")
    finally:
        db.close()


@pytest.mark.parametrize("signum", [signal.SIGBREAK] if os.name == "nt" else
                         [signal.SIGTERM, signal.SIGHUP])
def test_gate_termination_stops_tests_and_descendants(tmp_path, tmp_path_factory, signum):
    repo(tmp_path)
    (tmp_path / "test_app.py").write_text("""
import sqlite3, subprocess, sys
from pathlib import Path

def test_wait():
    db = sqlite3.connect('parent.db')
    db.execute('BEGIN IMMEDIATE')
    subprocess.run([sys.executable, 'child.py'], check=True)
    assert Path('ready').exists()
""")
    (tmp_path / "child.py").write_text("""
import sqlite3, time
from pathlib import Path
db = sqlite3.connect('child.db')
db.execute('BEGIN IMMEDIATE')
Path('ready').touch()
end = time.monotonic() + 10
while not Path('finish').exists() and time.monotonic() < end:
    time.sleep(0.02)
""")
    cmd = [sys.executable, "-m", "proofofwork.interfaces.cli", "check", "--root", str(tmp_path)]
    options = {"start_new_session": True}
    if os.name == "nt":
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    temporary = tmp_path_factory.mktemp("temporary")
    env = {**os.environ, "TMPDIR": str(temporary), "TEMP": str(temporary), "TMP": str(temporary)}
    gate = subprocess.Popen(cmd, env=env, **options)
    try:
        deadline = time.monotonic() + 15
        while not (tmp_path / "ready").exists() and time.monotonic() < deadline:
            assert gate.poll() is None
            time.sleep(0.02)
        assert (tmp_path / "ready").exists()
        if os.name == "nt":
            gate.send_signal(signal.CTRL_BREAK_EVENT)
            assert gate.wait(timeout=5) == 0xC000013A  # STATUS_CONTROL_C_EXIT
        else:
            os.killpg(gate.pid, signum)
            assert gate.wait(timeout=5) == -signum
        assert list(temporary.iterdir()) == []
        for name in ("parent.db", "child.db"):
            db = sqlite3.connect(tmp_path / name, timeout=0.5)
            try:
                db.execute("BEGIN IMMEDIATE")
            finally:
                db.close()
    finally:
        (tmp_path / "finish").touch()
        if gate.poll() is None:
            gate.kill()
            gate.wait(timeout=5)


def test_cumulative_suite_deadline_stops_later_commands(tmp_path, capsys):
    repo(tmp_path)
    path = tmp_path / "suites.json"
    commands = ["import time; time.sleep(1.2)", "import time; time.sleep(1.2)",
                "from pathlib import Path; Path('late').touch()"]
    path.write_text(json.dumps({"version": 1, "suites": [
        {"id": str(i), "cwd": ".", "argv": ["python", "-c", cmd], "timeout": 5,
         "prerequisites": [], "evidence": "exit-code"} for i, cmd in enumerate(commands)
    ]}))
    code = main(["check", "--root", str(tmp_path), "--suites-file", str(path),
                 "--coverage-policy", "test-only", "--time-budget", "2", "--json"])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 3 and not verdict["passed"]
    assert "--time-budget" in verdict["tool_error"]
    assert not (tmp_path / "late").exists()
    assert "tests failed" not in str(verdict["reasons"])


@pytest.mark.parametrize("phase", ["collection", "base", "cleanup", "report"])
def test_deadline_covers_whole_check(tmp_path, monkeypatch, phase):
    from proofofwork.core import budget

    base = repo(tmp_path)
    before = git(tmp_path, "worktree", "list")
    now = 0
    monkeypatch.setattr(budget, "monotonic", lambda: now)
    collect = gitdiff.collect_diff
    build = log.build_envelope
    original_git = gitdiff._git
    calls = []

    def diff(*args, **kwargs):
        nonlocal now
        now += 10 if phase == "collection" else 3
        return collect(*args, **kwargs)

    def run(sandbox, root, languages, **kwargs):
        nonlocal now
        calls.append(root)
        now += 7 if phase == "base" else 2
        return result()

    def plumbing(root, *args):
        nonlocal now
        value = original_git(root, *args)
        if phase == "cleanup" and args[:2] == ("worktree", "remove"):
            now += 5
        return value

    def envelope(**kwargs):
        nonlocal now
        now += 3
        return build(**kwargs)

    monkeypatch.setattr(gitdiff, "collect_diff", diff)
    monkeypatch.setattr(gitdiff, "_git", plumbing)
    monkeypatch.setattr(runner, "run_tests", run)
    monkeypatch.setattr(log, "build_envelope", envelope)
    verdict = engine.check(str(tmp_path), base, measure_base_coverage=True, time_budget=10)
    assert not verdict.passed and "--time-budget" in verdict.tool_error
    assert len(calls) == {"collection": 0, "base": 1, "cleanup": 1, "report": 2}[phase]
    assert not verdict.entry_hash
    assert git(tmp_path, "worktree", "list") == before


@pytest.mark.parametrize("failure", ["timeout", "missing", "interrupt"])
def test_incomplete_configured_evidence_is_a_tool_error(tmp_path, capsys, monkeypatch, failure):
    from proofofwork.core.sandbox import RunOutput

    repo(tmp_path)
    path = tmp_path / "suites.json"
    path.write_text(json.dumps({"version": 1, "suites": [
        {"id": "required", "cwd": ".", "argv": ["python", "-V"], "timeout": 5,
         "prerequisites": ["absent"] if failure == "missing" else [], "evidence": "exit-code"}
    ]}))

    def run(*args, **kwargs):
        if failure == "interrupt":
            raise KeyboardInterrupt
        return RunOutput(124, "tail", "", timed_out=True)

    monkeypatch.setattr(LocalSandbox, "run", run)
    code = main(["check", "--root", str(tmp_path), "--suites-file", str(path),
                 "--coverage-policy", "test-only", "--json"])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 3 and not verdict["passed"]
    assert "required" in verdict["tool_error"] and "rerun" in verdict["tool_error"]
    assert "tests failed" not in str(verdict["reasons"])


def test_builtin_command_timeout_is_not_a_failed_test(tmp_path, monkeypatch):
    from proofofwork.core.sandbox import RunOutput

    repo(tmp_path)
    calls = []

    def run(self, cmd, **kwargs):
        calls.append(cmd)
        if "-q" in cmd:
            return RunOutput(124, "waiting", "", timed_out=True)
        return RunOutput(0, "", "")

    monkeypatch.setattr(LocalSandbox, "run", run)
    verdict = engine.check(str(tmp_path))
    assert not verdict.passed and "timed out" in verdict.tool_error
    assert "rerun" in verdict.tool_error
    assert "-q" in calls[-1]  # no attempt to report partial coverage


def test_expiry_during_signing_cannot_commit_a_pass(tmp_path, monkeypatch):
    from proofofwork.core import budget
    from proofofwork.log import store

    repo(tmp_path)
    now = 0
    canonical = store.canonical

    def slow(envelope):
        nonlocal now
        now += 11
        return canonical(envelope)

    monkeypatch.setattr(budget, "monotonic", lambda: now)
    monkeypatch.setattr(store, "canonical", slow)
    path = tmp_path / "log.db"
    verdict = engine.check(str(tmp_path), run_tests=False, db_path=str(path), time_budget=10)
    assert not verdict.passed and "--time-budget" in verdict.tool_error
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT count(*) FROM entries").fetchone() == (0,)
    finally:
        db.close()


@pytest.mark.parametrize("measure_base", [False, True])
@pytest.mark.parametrize("scenario", ["docs", "all-skipped"])
def test_no_test_ran_is_a_failed_verdict(tmp_path, capsys, scenario, measure_base):
    repo(tmp_path)
    if scenario == "docs":
        git(tmp_path, "rm", "test_app.py")
        git(tmp_path, "commit", "-qm", "clean source tree")
        (tmp_path / "README.md").write_text("Documentation change")
        git(tmp_path, "add", "README.md")
    else:
        test = tmp_path / "test_app.py"
        test.write_text("import pytest\npytestmark = pytest.mark.skip(reason='fixture')\n"
                        + test.read_text())
        git(tmp_path, "add", "test_app.py")
        git(tmp_path, "commit", "-qm", "all tests skipped")
        (tmp_path / "app.py").write_text("value = 3\n")
    options = ["--measure-base-coverage"] if measure_base else []
    code = main(["check", "--root", str(tmp_path), "--json", *options])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 1 and not verdict["passed"] and verdict["tool_error"] == ""
    if measure_base:
        assert any(f["rule"] == "coverage-base-unavailable" for f in verdict["findings"])
    else:
        assert verdict["tests"]["ran"] is False
        assert verdict["tests"]["framework"] == ("pytest" if scenario == "all-skipped" else "")
        assert verdict["tests"]["passed"] is (False if scenario == "all-skipped" else None)


@pytest.mark.parametrize("measure_base", [False, True])
@pytest.mark.parametrize("missing", ["tests", "coverage"])
def test_missing_runner_evidence_cannot_be_a_verdict(
        tmp_path, monkeypatch, capsys, missing, measure_base):
    from proofofwork.types import TestResult

    repo(tmp_path)
    evidence = TestResult(framework="pytest") if missing == "tests" else result(coverage=None)
    monkeypatch.setattr(runner, "run_tests", lambda *args, **kwargs: evidence)
    options = ["--measure-base-coverage"] if measure_base else []
    code = main(["check", "--root", str(tmp_path), "--json", *options])
    verdict = json.loads(capsys.readouterr().out)
    assert code == 3 and not verdict["passed"] and "rerun" in verdict["tool_error"]


def test_interrupt_during_launch_reaps_process(tmp_path, monkeypatch):
    import _thread

    launch = subprocess.Popen
    children = []

    def interrupted(*args, **kwargs):
        children.append(launch(*args, **kwargs))
        _thread.interrupt_main()
        return children[0]

    monkeypatch.setattr(subprocess, "Popen", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            LocalSandbox().run([sys.executable, "-c", "import time; time.sleep(8)"], str(tmp_path))
        assert children[0].poll() is not None
    finally:
        for child in children:
            child.kill()
            child.wait(timeout=2)


def test_replay_cannot_restart_parent_budget(monkeypatch):
    from proofofwork.core import budget

    now = 0
    monkeypatch.setattr(budget, "monotonic", lambda: now)
    with budget.limit(10):
        for left in (10, 6, 2):
            with budget.limit(600):
                assert budget.remaining(60) == left
                now += 4
        with pytest.raises(budget.BudgetExceeded, match="--time-budget"):
            budget.checkpoint()
    assert budget.remaining(60) == 60


def test_git_commands_use_remaining_budget(tmp_path, monkeypatch):
    from proofofwork.core import budget

    repo(tmp_path)
    limits = []
    original = gitdiff._run_git

    def capture(*args, **kwargs):
        limits.append(kwargs["timeout"])
        return original(*args, **kwargs)

    monkeypatch.setattr(gitdiff, "_run_git", capture)
    with budget.limit(10):
        gitdiff.collect_diff(str(tmp_path))
    assert len(limits) > 1 and 0 < limits[-1] < limits[0] <= 10 + 1e-9  # the clock is a rounded float


@pytest.mark.parametrize("failure", [queue.Empty(), subprocess.TimeoutExpired("git", 1)])
def test_git_timeout_reports_the_limiting_budget(tmp_path, monkeypatch, failure):
    from proofofwork.core import budget

    limits = []

    def timeout(*args, **kwargs):
        limits.append(kwargs["timeout"])
        raise failure

    monkeypatch.setattr(gitdiff, "_run_git", timeout)
    with budget.limit(10), gitdiff.git_budget(120), pytest.raises(budget.BudgetExceeded, match="--time-budget"):
        gitdiff._git_with_input(str(tmp_path), "HEAD\n", "cat-file", "--batch-check")
    with budget.limit(100), gitdiff.git_budget(5), pytest.raises(gitdiff.GitError, match="seconds"):
        gitdiff._git(str(tmp_path), "status")
    with budget.limit(100), gitdiff.git_budget(300), pytest.raises(gitdiff.GitError, match="60 seconds"):
        gitdiff._git(str(tmp_path), "status")
    assert 0 < limits[1] <= 5 + 1e-9 < limits[0] <= 10 + 1e-9  # the clock is a rounded float
    assert limits[2] == 60


def test_expired_check_allows_only_shared_worktree_cleanup_grace(tmp_path, monkeypatch):
    from proofofwork.core import budget

    now = 0
    limits = []

    def remove(argv, **kwargs):
        assert argv[-3:-1] == ["worktree", "remove"]
        limits.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(budget, "monotonic", lambda: now)
    monkeypatch.setattr(gitdiff, "_run_git", remove)
    with budget.limit(10):
        now = 10
        with pytest.raises(budget.BudgetExceeded):
            gitdiff._git(str(tmp_path), "status")
        for now in (10, 11):
            gitdiff._git(str(tmp_path), "worktree", "remove", "tree")
        now = 12
        with pytest.raises(budget.BudgetExceeded):
            gitdiff._git(str(tmp_path), "worktree", "remove", "tree")
    assert limits == [2, 1]


def test_check_deadline_interrupts_snapshot_walk(tmp_path, monkeypatch):
    from proofofwork.core import budget

    (tmp_path / "tracked.py").touch()
    now = 0
    monkeypatch.setattr(budget, "monotonic", lambda: now)
    with budget.limit(10):
        phase = gitdiff._Budget(engine._PREPARATION_SECONDS)
        assert phase.remaining() == 10
        now = 10
        with pytest.raises(budget.BudgetExceeded):
            engine._prepare_staged_dependencies(str(tmp_path), str(tmp_path), set(), budget=phase)


@pytest.mark.parametrize("seconds", ["-1", "0"])
def test_invalid_budget_rejected_before_collection(tmp_path, capsys, seconds):
    code = main(["check", "--root", str(tmp_path), "--time-budget", seconds, "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 3 and not data["passed"]
    assert "--time-budget" in data["tool_error"] and "positive" in data["tool_error"]


SIGNALS = [signal.SIGBREAK] if os.name == "nt" else [signal.SIGTERM, signal.SIGHUP]


def ended(tmp_path, script, signum):
    """Run a script with an empty temporary folder. It must end by the signal and leave nothing there."""
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    env = {**os.environ, "TMPDIR": str(temporary), "TEMP": str(temporary), "TMP": str(temporary)}
    done = subprocess.run([sys.executable, "-c", script, str(int(signum))], cwd=tmp_path, env=env, timeout=60,
                          capture_output=True, text=True, check=False)
    assert done.returncode == (0xC000013A if os.name == "nt" else -signum), done.stderr
    assert list(temporary.iterdir()) == []


@pytest.mark.parametrize("signum", SIGNALS)
@pytest.mark.parametrize("step", ["add", "remove"])
def test_a_signal_while_git_changes_worktrees_leaves_none_behind(tmp_path, step, signum):
    root = tmp_path / "root"
    root.mkdir()
    repo(root)
    ended(tmp_path, f"""
import signal, sys
from proofofwork import engine
from proofofwork.core import gitdiff
from proofofwork.core.cancel import clean_exit

run = gitdiff._git

def interrupted(root, *args):
    if args[:2] == ("worktree", {step!r}):
        signal.raise_signal(int(sys.argv[1]))
        signal.raise_signal(signal.SIGINT)
    return run(root, *args)

gitdiff._git = interrupted
with clean_exit(), engine._snapshot("root", "HEAD", set(), staged=False):
    pass
""", signum)
    listed = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=root, capture_output=True, text=True,
                            check=True).stdout
    assert listed.count("worktree ") == 1


@pytest.mark.parametrize("signum", SIGNALS)
def test_a_signal_never_leaves_a_new_baseline_without_its_signed_entry(tmp_path, signum):
    root = tmp_path / "root"
    root.mkdir()
    repo(root)
    ended(tmp_path, """
import os, signal, sys
from proofofwork import log
from proofofwork.interfaces.cli import main

write = log.record

def interrupted(*args):
    signal.raise_signal(int(sys.argv[1]))
    return write(*args)

log.record = interrupted
os.chdir("root")
main(["check", "--update-baseline"])
""", signum)
    assert (root / ".proofofwork/baseline.json").exists()
    assert main(["verify-log", "--db", str(root / ".proofofwork/log.db")]) == 0


@pytest.mark.parametrize("signum", SIGNALS)
def test_a_second_signal_or_a_nested_block_does_not_cut_the_clean_up_short(tmp_path, signum):
    ended(tmp_path, """
import os, signal, sys
from proofofwork.core.cancel import clean_exit, interrupt_guard, temporary_directory

with clean_exit(), temporary_directory():
    try:
        with clean_exit(), interrupt_guard():
            signal.raise_signal(int(sys.argv[1]))
    finally:
        if os.name != "nt":  # there, only the guard holds signals back
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGHUP)
""", signum)


def test_ctrl_c_during_the_clean_up_waits_for_it(tmp_path):
    seen = []
    with pytest.raises(KeyboardInterrupt), interrupt_guard():
        with interrupt_guard():
            signal.raise_signal(signal.SIGINT)
        seen.append("the outer block still finished")
    assert seen
