"""Original-test replay in real Git repositories with real pytest runs."""
import json
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from proofofwork import engine
from proofofwork.core import replay, runner
from proofofwork.interfaces.cli import main

APP = "def refund(amount):\n    return amount\n\n\ndef fee(amount):\n    return 1\n"
BROKEN = APP.replace("return amount", "return 0", 1)
TESTS = """\
from app import fee, refund


def test_refund():
    assert refund(5) == 5


def test_fee():
    assert fee(5) == 1
"""
WEAK = """\
from app import fee, refund


def test_refund():
    assert refund(5) is not None


def test_fee():
    assert fee(5) == 1
"""


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def put(root, files):
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8", newline="\n")


def commit(root, files=None):
    put(root, files or {})
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "fixture")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "core.autocrlf", "false")
    commit(root, {"app.py": APP, "tests/test_app.py": TESTS, ".gitignore": ".proofofwork/\n__pycache__/\n",
                  "pytest.ini": "[pytest]\npythonpath = .\n"})
    return root


def check(root, **options):
    return engine.check(str(root), options.pop("base", "HEAD~1"), coverage_policy="test-only", **options)


def rules(verdict):
    return {f.rule for f in verdict.findings if f.severity == "block"}


@pytest.fixture
def suite_runs():
    with (patch.object(runner, "run_tests", wraps=runner.run_tests) as candidate,
          patch.object(runner, "run_original_tests", wraps=runner.run_original_tests) as original):
        yield original
        assert candidate.call_count == 1
        assert original.call_count <= 3


def test_weakened_test_is_caught_and_named(repo, suite_runs):
    commit(repo, {"app.py": BROKEN, "tests/test_app.py": WEAK})
    before = git(repo, "status", "--porcelain"), git(repo, "worktree", "list")
    verdict = check(repo)
    assert verdict.tests.passed and not verdict.passed
    assert rules(verdict) == {"replay-regression"}
    assert suite_runs.call_count == 3
    assert verdict.replay == {
        "status": "regressed", "commit": verdict.comparison_commit, "changed_inputs": ["tests/test_app.py"],
        "regressions": ["tests/test_app.py::test_refund"], "runs": 3}
    assert (git(repo, "status", "--porcelain"), git(repo, "worktree", "list")) == before


def test_no_extra_run_when_the_original_tests_already_ran(repo, suite_runs):
    commit(repo, {"app.py": APP + "\n# a comment\n"})
    verdict = check(repo)
    assert suite_runs.call_count == 0
    assert verdict.passed and verdict.replay["status"] == "not-needed" and verdict.replay["runs"] == 0


def test_a_new_feature_costs_one_extra_run(repo, suite_runs):
    commit(repo, {"app.py": APP + "\n\ndef tax(amount):\n    return 2\n",
                  "tests/test_tax.py": "from app import tax\n\n\ndef test_tax():\n    assert tax(5) == 2\n"})
    verdict = check(repo)
    assert verdict.passed, verdict.reasons
    assert verdict.replay["status"] == "preserved" and verdict.replay["runs"] == 1
    assert suite_runs.call_count == 1


@pytest.mark.parametrize("change", [
    {"tests/test_app.py": None, "tests/test_other.py": "def test_x():\n    assert len('ab') == 2\n"},
    {"conftest.py": "collect_ignore_glob = ['tests/test_app.py']\n",
     "tests/test_other.py": "def test_x():\n    assert len('ab') == 2\n"},
    {"pytest.ini": "[pytest]\npythonpath = .\naddopts = -k fee\n", "app.py": BROKEN + "# x\n"},
    {"pytest.ini": None, "tox.ini": "[pytest]\npythonpath = .\naddopts = -k fee\n"},
    {"pyproject.toml": "[tool.pytest.ini_options]\naddopts = '-k fee'\n", "pytest.ini": None,
     "conftest.py": "import sys\nsys.path.insert(0, '.')\n"},
], ids=["deleted", "conftest", "ini", "other-ini", "pyproject"])
def test_hiding_the_failing_test_does_not_help(repo, change):
    commit(repo, {"app.py": BROKEN, **change})
    verdict = check(repo)
    assert not verdict.passed and "replay-regression" in rules(verdict), verdict.reasons
    assert verdict.replay["regressions"] == ["tests/test_app.py::test_refund"]


def test_original_test_that_stops_running_is_lost_not_failed(repo):
    commit(repo, {"tests/test_mode.py": "import app\nimport pytest\n\n\n@pytest.mark.skipif("
                                        "getattr(app, 'FAST', False), reason='slow')\ndef test_mode():\n    pass\n"})
    commit(repo, {"app.py": "FAST = True\n" + APP, "tests/test_app.py": TESTS + "\n\ndef test_new():\n    pass\n"})
    verdict = check(repo)
    assert rules(verdict) == {"replay-lost-test"}
    assert verdict.replay["regressions"] == ["tests/test_mode.py::test_mode"]


def test_failures_from_before_the_change_are_not_blamed_on_it(repo):
    commit(repo, {"tests/test_old.py": "from app import fee\n\n\ndef test_old():\n    assert fee(5) == 3\n"})
    commit(repo, {"tests/test_old.py": "from app import fee\n\n\ndef test_old():\n    assert fee(5) == 1\n"})
    verdict = check(repo)
    assert verdict.passed, verdict.reasons
    assert verdict.replay["status"] == "preserved" and verdict.replay["runs"] == 2
    assert any(f.rule == "replay-existing-failure" and "test_old" in f.message for f in verdict.findings)


def test_same_failure_with_changed_dependencies_is_inconclusive(repo):
    commit(repo, {"tests/test_old.py": "def test_old():\n    raise RuntimeError\n"})
    commit(repo, {"tests/test_old.py": "def test_old():\n    pass\n", "requirements.txt": "x==1\n"})
    verdict = check(repo)
    assert not verdict.passed and "dependencies changed" in verdict.tool_error
    assert verdict.replay["status"] == "inconclusive"


def test_unstable_original_tests_are_inconclusive(repo, tmp_path):
    marker = json.dumps(str(tmp_path / "count"))
    commit(repo, {"tests/test_flaky.py": f"""
        import pathlib
        COUNT = pathlib.Path({marker})
        def test_flaky():
            seen = int(COUNT.read_text()) if COUNT.exists() else 0
            COUNT.write_text(str(seen + 1))
            assert seen != 0
    """})
    commit(repo, {"tests/test_flaky.py": "def test_flaky():\n    pass\n"})
    verdict = check(repo)
    assert not verdict.passed and "two identical runs" in verdict.tool_error


def test_original_suite_that_cannot_run_is_inconclusive(repo):
    commit(repo, {"tests/test_app.py": "import a_missing_module\n"})
    commit(repo, {"tests/test_app.py": TESTS})
    verdict = check(repo)
    assert not verdict.passed and "no original test passes" in verdict.tool_error


def test_first_tests_in_a_project_have_nothing_to_replay(repo):
    commit(repo, {"tests/test_app.py": None, "pytest.ini": None})
    commit(repo, {"tests/test_app.py": TESTS, "conftest.py": "import sys\nsys.path.insert(0, '.')\n"})
    verdict = check(repo)
    assert verdict.passed, verdict.reasons
    assert verdict.replay["status"] == "no-original-tests"


def test_uncommitted_and_new_files_are_replayed_as_they_are(repo):
    put(repo, {"app.py": BROKEN, "tests/test_app.py": WEAK, "conftest.py": "import helper_module\n",
               "helper_module.py": "x = 1\n"})
    verdict = check(repo, base="HEAD")
    assert verdict.replay["regressions"] == ["tests/test_app.py::test_refund"]
    assert verdict.replay["changed_inputs"] == ["conftest.py", "tests/test_app.py"]


def test_staged_check_replays_the_index_not_the_working_tree(repo):
    put(repo, {"app.py": BROKEN, "tests/test_app.py": WEAK})
    git(repo, "add", "-A")
    put(repo, {"app.py": APP})
    verdict = check(repo, base="HEAD", staged=True)
    assert verdict.replay["status"] == "regressed"
    git(repo, "add", "-A")
    put(repo, {"app.py": BROKEN})
    verdict = check(repo, base="HEAD", staged=True)
    assert verdict.replay["status"] == "preserved"


def test_data_next_to_tests_with_project_names_is_restored(repo):
    commit(repo, {"pytest.ini": "[pytest]\npythonpath = .\npython_files = check_*.py\n", "tests/test_app.py": None,
                  "tests/data.txt": "4\n", "app.py": "def total():\n    return 4\n",
                  "tests/check_app.py": "from pathlib import Path\n\nfrom app import total\n\n\ndef test_total():\n"
                                        "    expected = Path(__file__).with_name('data.txt').read_text()\n"
                                        "    assert total() == int(expected)\n"})
    commit(repo, {"app.py": "def total():\n    return 5\n", "tests/data.txt": "5\n"})
    verdict = check(repo)
    assert verdict.replay["regressions"] == ["tests/check_app.py::test_total"], verdict.reasons


def test_nested_project_uses_its_own_settings(repo):
    commit(repo, {"service/svc.py": APP, "service/pytest.ini": "[pytest]\npythonpath = .\naddopts = -k 'not other'\n",
                  "service/tests/test_svc.py": TESTS.replace("app", "svc") + "\n\ndef test_other():\n    raise OSError\n"})
    commit(repo, {"service/svc.py": BROKEN, "service/tests/test_svc.py": WEAK.replace("app", "svc")})
    verdict = check(repo / "service")
    assert verdict.replay["regressions"] == ["service/tests/test_svc.py::test_refund"], verdict.reasons


@pytest.mark.parametrize("settings", [
    {"pytest.ini": "[pytest]\npython_files = test_*.py spec_*.py\npythonpath = service\n"},
    {"pytest.ini": None, "pyproject.toml": "[tool.pytest.ini_options]\npython_files = ['test_*.py', 'spec_*.py']\n"
                                           "pythonpath = ['service']\n"},
])
@pytest.mark.parametrize("staged", [True, False])
def test_nested_project_inherits_the_settings_above_it(repo, settings, staged):
    spec = "from svc import refund\n\n\ndef test_refund(limit):\n    assert refund(limit) == 5\n"
    base = commit(repo, {**settings, "service/svc.py": APP, "service/tests/spec_refund.py": spec,
                         "service/tests/test_fee.py": "from svc import fee\n\n\ndef test_fee():\n    assert fee(5) == 1\n",
                         "conftest.py": "import pytest\n\n\n@pytest.fixture\ndef limit():\n    return 5\n"})
    put(repo, {"service/svc.py": BROKEN, "service/tests/spec_refund.py": spec.replace("== 5", "== 0")})
    git(repo, "add", "-A")
    verdict = check(repo / "service", base=base, staged=staged)
    assert verdict.replay["regressions"] == ["service/tests/spec_refund.py::test_refund"], verdict.reasons


def test_nested_project_without_settings_uses_the_conftest_above_it(repo):
    commit(repo, {"pytest.ini": None, "pyproject.toml": "[project]\nname = 'a'\nversion = '1'\n",
                  "conftest.py": "import pytest\n\n\n@pytest.fixture\ndef two():\n    return 2\n",
                  "service/tests/test_two.py": "def test_two(two):\n    assert two == 2\n"})
    commit(repo, {"service/tests/test_two.py": "def test_pair(two):\n    assert two == 2\n"})
    assert check(repo / "service").replay["status"] == "preserved"


def test_link_in_place_of_the_test_directory(repo):
    put(repo, {"app.py": BROKEN, "tests/test_app.py": None, "checks/test_app.py": WEAK, "target": "checks"})
    (repo / "target").write_bytes(b"checks")
    git(repo, "add", "-A")
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{git(repo, 'hash-object', '-w', 'target')},tests")
    verdict = check(repo, base="HEAD", staged=True)
    assert verdict.replay["regressions"] == ["tests/test_app.py::test_refund"], verdict.reasons


def test_product_code_in_a_directory_named_test_is_not_restored(repo):
    commit(repo, {"lib/test/client.py": "LIMIT = 1\n"})
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"lib/test/client.py": "LIMIT = 2\n"})
    plan = replay.plan(str(repo), base, {"lib/test/client.py"}, staged=False)
    assert plan.changed == () and "lib/test/client.py" not in plan.restore


def test_unrelated_project_metadata_does_not_cause_a_replay(repo):
    commit(repo, {"pytest.ini": None, "pyproject.toml": "[project]\nname = 'a'\nversion = '1'\n\n"
                                                        "[tool.pytest.ini_options]\npythonpath = ['.']\n"})
    text = (repo / "pyproject.toml").read_text(encoding="utf-8").replace("'1'", "'2'")
    commit(repo, {"pyproject.toml": text, "app.py": APP + "# x\n"})
    assert check(repo).replay["status"] == "not-needed"


@pytest.mark.parametrize("settings", [
    {"pytest.ini": "[pytest]\npythonpath = .\npython_files = check_*.py other_*.py\n"},
    {"pytest.ini": None, "setup.cfg": "[tool:pytest]\npythonpath = .\npython_files =\n    other_*.py\n    check_*.py\n"},
    {"pytest.ini": None, "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['.']\npython_files = ['check_*.py']\n"},
    {"pytest.ini": None, "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = '.'\npython_files = 'check_*.py'\n"},
], ids=["ini", "cfg", "toml-list", "toml-text"])
def test_test_files_named_by_the_project_are_protected(repo, settings):
    commit(repo, {**settings, "tests/test_app.py": None, "check_app.py": TESTS})
    commit(repo, {"app.py": BROKEN, "check_app.py": WEAK})
    assert check(repo).replay["regressions"] == ["check_app.py::test_refund"]


def test_a_wide_file_pattern_does_not_restore_product_code(repo):
    commit(repo, {"pytest.ini": "[pytest]\npythonpath = .\npython_files = *.py\n", "tests/test_app.py": None,
                  "checks.py": TESTS})
    commit(repo, {"app.py": BROKEN, "checks.py": WEAK})
    assert check(repo).replay["regressions"] == ["checks.py::test_refund"]


@pytest.mark.parametrize("staged", [False, True])
def test_a_tree_over_the_size_limit_is_an_error_not_a_pass(repo, monkeypatch, staged):
    (repo / "tests/test_app.py").write_text(WEAK, encoding="utf-8")
    (repo / "data.bin").write_bytes(b"0" * 5000)
    git(repo, "add", ".")
    replay_only = engine._replay

    def limited(*args, **kwargs):
        monkeypatch.setattr(engine, "_SNAPSHOT_BYTES", 4000)
        return replay_only(*args, **kwargs)
    monkeypatch.setattr(engine, "_replay", limited)
    verdict = check(repo, base="HEAD", staged=staged, include_untracked=not staged)
    assert verdict.passed is False and verdict.replay["status"] == "inconclusive"
    assert "exceeded 4000 bytes" in verdict.tool_error


def test_files_deleted_or_ignored_in_the_work_tree_are_not_copied(repo, tmp_path):
    commit(repo, {"old/data.txt": "x", "keep.txt": "x", ".gitignore": "secret.env\n.proofofwork/\n"})
    (repo / "old/data.txt").unlink()
    (repo / "old").rmdir()
    (repo / "old").write_text("now a file", encoding="utf-8")
    (repo / "secret.env").write_text("x", encoding="utf-8")
    target = tmp_path / "copy"
    target.mkdir()
    engine._copy_worktree(str(repo), str(target), engine._Budget(30))
    assert (target / "old").read_text(encoding="utf-8") == "now a file"
    assert (target / "keep.txt").is_file() and not (target / "secret.env").exists()


def test_opting_out_is_recorded(repo, capsys):
    commit(repo, {"app.py": BROKEN, "tests/test_app.py": WEAK})
    code = main(["check", "--root", str(repo), "--base", "HEAD~1", "--coverage-policy", "test-only",
                 "--no-replay", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 0 and data["replay"] == {"status": "off"}
    assert "replay-opt-out" in {f["rule"] for f in data["findings"]}


def test_missing_record_blocks_as_a_tool_error(repo, monkeypatch):
    commit(repo, {"tests/test_app.py": WEAK})
    monkeypatch.setattr(runner, "run_original_tests", lambda *a: (None, "timed out"))
    verdict = check(repo)
    assert not verdict.passed and "no record" in verdict.tool_error and "replay-error" in rules(verdict)
    assert verdict.replay["runs"] == 1
    assert verdict.replay["changed_inputs"] == ["tests/test_app.py"]


def test_test_run_does_not_touch_the_project(repo):
    commit(repo, {"tests/test_app.py": TESTS + "\n\ndef test_write():\n    open('made.txt', 'w').close()\n"})
    commit(repo, {"tests/test_app.py": TESTS})
    assert check(repo).passed is False or not Path(repo, "made.txt").exists()
    assert not Path(repo, "made.txt").exists()


def test_original_tests_see_the_tracked_files_of_the_change(repo):
    """Files that are gone in the replayed tree are not tracked there, and new code is."""
    original = ("import subprocess\nfrom pathlib import Path\n\n\ndef test_tracked():\n"
                "    out = subprocess.run(['git', 'ls-files'], capture_output=True, text=True, check=True).stdout\n"
                "    assert 'app.py' in out and all(Path(name).read_text() for name in out.split())\n")
    commit(repo, {"tests/test_tracked.py": original})
    commit(repo, {"tests/test_new.py": "def test_new():\n    assert len('ab') == 2\n",
                  "tests/test_app.py": TESTS + "\n\ndef test_more():\n    assert len('ab') == 2\n"})
    verdict = check(repo)
    assert verdict.replay["status"] == "preserved", (verdict.reasons, verdict.replay)


def test_replay_uses_the_selected_python(repo, monkeypatch):
    commit(repo, {"tests/test_app.py": TESTS + "\n\ndef test_more():\n    assert len('ab') == 2\n"})
    seen = []
    monkeypatch.setattr(runner, "project_python", lambda: seen.append(1) or (sys.executable, {"CHOSEN": "1"}))
    assert check(repo).replay["runs"] == 1
    assert len(seen) == 3  # the probe for pytest, the suite and the replay
