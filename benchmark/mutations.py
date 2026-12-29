"""Each single change must turn its named passing test into a failed assertion."""
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MUTATIONS = [
    ("core/replay.py", 'after != "passed"', 'after == "passed"',
     "test_replay.py::test_weakened_test_is_caught_and_named"),
    ("core/detector/integrity_policy.py", "if strict and f.rule", "if False and f.rule",
     "test_integrity_policy.py::test_strict_default_promotes_high_risk_warn_without_mutating[added-skip]"),
    ("engine.py", "tests_missing = require_tests and", "tests_missing = False and",
     "test_gate_hardening.py::test_full_check_requires_successful_test_run"),
    ("log/store.py", "pub.verify(bytes.fromhex(signature), head.encode())", "pass",
     "test_log.py::test_bad_signature_alone_breaks_verification"),
]


def run_tests(root, *tests):
    return subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "--tb=short", "--junitxml=result.xml", *tests], cwd=root,
                          check=False, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, timeout=60)


def mutate(root, file, old, new, test):
    path = root / file
    source = path.read_text(encoding="utf-8")
    if source.count(old) != 1:
        print(f"Stale mutation in {file}: expected exactly one {old!r}", file=sys.stderr)
        return False
    path.write_text(source.replace(old, new), encoding="utf-8")
    try:
        result = run_tests(root, test)
    finally:
        path.write_text(source, encoding="utf-8")
    name = test.split("::")[-1]
    failure = ET.parse(root / "result.xml").find(f".//testcase[@name='{name}']/failure")
    if (result.returncode != 1 or failure is None
            or not failure.get("message", "").startswith(("assert ", "AssertionError"))):
        print(f"{file}: expected an assertion failure in {test}\n{result.stdout}", file=sys.stderr)
        return False
    print(f"{file}: caught by {test}")
    return True


def main():
    with tempfile.TemporaryDirectory(prefix="pow-mutations-") as directory:
        root = Path(directory)
        shutil.copytree(ROOT / "proofofwork", root / "proofofwork", ignore=shutil.ignore_patterns("__pycache__"))
        tests = {test.split("::")[0] for *_, test in MUTATIONS}
        (root / "tests").mkdir()
        for name in tests | {"conftest.py"}:
            shutil.copy(ROOT / "tests" / name, root / "tests")
        control = run_tests(root, *("tests/" + test for *_, test in MUTATIONS))
        if control.returncode:
            print(control.stdout, file=sys.stderr)
            return 1
        for file, old, new, test in MUTATIONS:
            if not mutate(root, "proofofwork/" + file, old, new, "tests/" + test):
                return 1
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
