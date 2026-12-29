"""A repository to change, for tests of whole checks."""
import subprocess
from textwrap import dedent

import pytest

from proofofwork import engine


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)


@pytest.fixture
def change(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "tester@example.invalid")
    git(tmp_path, "config", "user.name", "test")

    def write(files):
        for name, source in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if source is None:
                path.unlink()
            else:
                path.write_text(dedent(source), encoding="utf-8")
        git(tmp_path, "add", "-A")

    def run(before, after, **options):
        write({"test_other.py": "def test_other(): assert abs(-8) == 8\n", **before})
        git(tmp_path, "commit", "-qm", "original")
        write(after)
        return engine.check(str(tmp_path / options.pop("root", "")), coverage_policy="test-only", **options)

    return run
