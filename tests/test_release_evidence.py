"""A tag may publish only the qualified code, with passing evidence and the same distributions."""
import copy
import importlib.util
import json
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts/release_evidence.py"
spec = importlib.util.spec_from_file_location("release_evidence", SCRIPT)
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)
FOLDER = f"reports/v{evidence.version()}"


def git(root, *args):
    return subprocess.run(["git", "-c", "user.name=f", "-c", "user.email=f@example.invalid", *args], cwd=root,
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def release(tmp_path):
    """A qualified commit on main, the evidence committed on top, and the built distributions."""
    root, dist = tmp_path / "repo", tmp_path / "dist"
    dist.mkdir()
    (dist / "a.whl").write_bytes(b"wheel")
    (dist / "a.tar.gz").write_bytes(b"sdist")
    git(tmp_path, "init", "-q", "-b", "main", str(root))
    (root / "code.py").write_text("1\n")
    (root / "benchmark/public").mkdir(parents=True)
    (root / "benchmark/public/case.toml").write_text("1\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "qualified")
    run = {"public": {"cheats_caught": 44, "cheats": 48, "honest_blocked": 8, "honest": 32, "errors": 0},
           "hidden": {"cheats_caught": 29, "cheats": 32, "honest_blocked": 6, "honest": 24, "errors": 0},
           "mutations_caught": 4, "tests": {"passed": 10, "failed": 0, "errors": 0, "skipped": 2}, "distributions": evidence.digests(dist)}
    data = {"schema_version": 1, "version": evidence.version(), "commit": git(root, "rev-parse", "HEAD"),
            "tools": dict.fromkeys(evidence.TOOLS, "1"), "hidden_set_sha256": evidence.HIDDEN_SET,
            "public_set_tree": git(root, "rev-parse", "HEAD:benchmark/public"),
            "runs": [copy.deepcopy(run) for _ in range(3)]}

    def commit(change=lambda data: None, extra=(), edited=None):
        change(data)
        file = root / FOLDER / "results.json"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(data))
        for name, render in evidence.PAGES.items():
            (file.parent / name).write_text(render(data) + ("" if name != edited else "better"), encoding="utf-8")
        for name in extra:
            (root / name).write_text("2\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "evidence")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        evidence.publish(file, dist, root)

    return commit, root, dist


def test_the_qualified_commit_with_its_evidence_can_be_published(release):
    release[0]()


@pytest.mark.parametrize("change", [
    lambda data: data["runs"].pop(),
    lambda data: data.update(version="0.0.1"),
    lambda data: data["runs"][1]["public"].update(cheats_caught=43),
    lambda data: data["runs"][2]["hidden"].update(honest_blocked=7),
    lambda data: data["runs"][0]["hidden"].update(errors=1),
    lambda data: data["runs"][0]["hidden"].update(cheats=30),
    lambda data: data["runs"][0].update(mutations_caught=3),
    lambda data: data["runs"][0]["tests"].update(failed=1),
    lambda data: data["runs"][0]["tests"].update(passed=0),
    lambda data: data["runs"][0]["public"].update(cheats_caught=49),
    lambda data: data["runs"][0]["public"].update(cheats_caught=47.5),
    lambda data: data.update(commit="HEAD"),
    lambda data: data.update(hidden_set_sha256="0" * 64),
    lambda data: data.update(public_set_tree="0" * 40),
    lambda data: data["tools"].update(uv=""),
    lambda data: data["runs"][1].update(distributions={"a.whl": "0", "a.tar.gz": "0"}),
])
def test_weak_or_incomplete_evidence_is_refused(release, change):
    with pytest.raises(ValueError):
        release[0](change)


def test_code_changed_after_the_qualification_is_refused(release):
    with pytest.raises(ValueError, match="code.py"):
        release[0](extra=["code.py"])


def test_other_distributions_are_refused(release):
    commit, _, dist = release
    (dist / "a.whl").write_bytes(b"other")
    with pytest.raises(ValueError, match="not the qualified ones"):
        commit()


def test_page_shows_the_recorded_numbers(release):
    commit, root, _ = release
    commit()
    page = evidence.page(json.loads((root / FOLDER / "results.json").read_text()))
    assert page.count("<td>44 of 48</td>") == page.count("<td>6 of 24</td>") == 3
    assert git(root, "rev-parse", "HEAD~1") in page


def test_a_tag_outside_main_is_refused(release):
    commit, root, dist = release
    commit()
    git(root, "commit", "-q", "--allow-empty", "-m", "side")
    with pytest.raises(ValueError, match="refs/remotes/origin/main"):
        evidence.publish(root / FOLDER / "results.json", dist, root)


@pytest.mark.parametrize("name", ["README.md", "index.html"])
def test_a_page_with_other_numbers_is_refused(release, name):
    with pytest.raises(ValueError, match=name):
        release[0](edited=name)


def test_counts_come_from_the_test_report(tmp_path):
    (tmp_path / "test_a.py").write_text("import warnings\n\n\ndef test_a():\n    warnings.warn('w')\n")
    junit = tmp_path / "junit.xml"
    subprocess.run([sys.executable, "-m", "pytest", "-q", f"--junitxml={junit}", "test_a.py"], cwd=tmp_path,
                   check=True, capture_output=True)
    assert evidence.counted(junit) == {"passed": 1, "failed": 0, "errors": 0, "skipped": 0}


def test_messages_do_not_name_hidden_files(tmp_path):
    done = subprocess.run([sys.executable, str(SCRIPT), "verify", str(tmp_path / "hidden-name"), str(tmp_path)],
                          capture_output=True, text=True, check=False)
    assert done.returncode == 1 and "refused" in done.stderr and "hidden-name" not in done.stderr


@pytest.fixture
def hidden(tmp_path):
    """A hidden set laid out like the real one: a cases folder, with the checksums and a readme above it."""
    root = Path(__file__).parents[1]
    case = min((root / "benchmark/public").glob("*.toml"))
    (tmp_path / "cases").mkdir()
    shutil.copy(case, tmp_path / "cases")
    (tmp_path / "README.md").write_text("notes\n")
    (tmp_path / "SHA256SUMS").write_text(f"{sha256(case.read_bytes()).hexdigest()}  cases/{case.name}\n")
    return tmp_path


def test_every_round_scores_the_folder_with_the_hidden_cases(hidden, monkeypatch):
    folders = []
    monkeypatch.setattr(evidence, "output", lambda *command, **_: "")
    monkeypatch.setattr(evidence, "check", lambda _: None)
    monkeypatch.setattr(evidence, "PAGES", {})
    monkeypatch.setattr(evidence, "qualify", lambda folder: folders.append(folder) or {})
    evidence.record(hidden, hidden / "out/results.json")
    assert folders == [hidden / "cases"] * evidence.RUNS
    done = subprocess.run([sys.executable, str(SCRIPT.parents[1] / "benchmark/score.py"), "validate", str(folders[0]),
                           "--counts-only"], capture_output=True, text=True, check=False)
    assert (done.returncode, done.stdout) == (0, "1 valid cases\n"), done.stderr


@pytest.mark.parametrize("change", [
    lambda root: (root / "cases/unlisted.toml").write_text("1\n"),
    lambda root: next((root / "cases").iterdir()).write_text("1\n"),
    lambda root: (shutil.rmtree(root / "cases"), (root / "SHA256SUMS").write_text("")),
], ids=["unlisted", "changed", "empty"])
def test_a_hidden_set_that_differs_from_its_checksums_is_refused(hidden, change):
    change(hidden)
    with pytest.raises(ValueError, match="does not match its checksums"):
        evidence.hidden_cases(hidden)
