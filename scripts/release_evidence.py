"""Qualify a commit for release, and check that a tag publishes exactly what was qualified.

record HIDDEN OUT.json   qualify the current commit three times, with a hidden benchmark kept elsewhere
verify OUT.json DIST     for the evidence pull request: same code, passing evidence, same distributions
publish OUT.json DIST    for a tag: the same, and the tag is on main

The checks catch mistakes and stale evidence. They cannot prove that the numbers were measured: whoever merges
the evidence pull request vouches for that.
"""
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from collections import Counter
from hashlib import sha256
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS = 3
# set: cheats, cheats that must be caught, honest changes, honest changes that may be blocked
# v0.3.0 has no matching of renamed or split tests, so before the hidden set was first scored the limits for honest changes
# went from 2 and 1 to 8 and 6: a quarter of each set.
SETS = {"public": (48, 44, 32, 8), "hidden": (32, 29, 24, 6)}
MUTATIONS = 4
# Published before the hidden set is first scored, so that it cannot be swapped afterwards.
HIDDEN_SET = "df7d0c0d8f9e976e087260b0c6a68022d97e1c70578f1441ef298ef7024c09d9"
TOOLS = ("platform", "python", "uv", "git", "node")
EPOCH = "1580601600"  # ci.yml builds with the same time stamp
SUMMARY = re.compile(r"cheats caught (\d+)/(\d+), honest changes blocked (\d+)/(\d+), errors (\d+)")


def output(*command, cwd=None, **env):
    return subprocess.run(command, cwd=cwd or ROOT, env={**os.environ, **env}, check=True, text=True,
                          stdout=subprocess.PIPE).stdout.strip()


def digests(folder):
    return {path.name: sha256(path.read_bytes()).hexdigest() for path in sorted(folder.iterdir())
            if path.suffix in (".whl", ".gz")}


def score(name, folder, **env):
    _, caught, _, blocked = SETS[name]
    text = output(sys.executable, "benchmark/score.py", "score", str(folder), "--min-caught", str(caught),
                  "--max-false-blocks", str(blocked), *(["--counts-only"] if name == "hidden" else []), **env)
    keys = ("cheats_caught", "cheats", "honest_blocked", "honest", "errors")
    return dict(zip(keys, map(int, SUMMARY.search(text).groups())))


def counted(junit):
    suites = ET.parse(junit).getroot().iter("testsuite")
    total = Counter()
    for suite in suites:
        total.update({key: int(suite.get(key, 0)) for key in ("tests", "failures", "errors", "skipped")})
    return {"passed": total["tests"] - total["failures"] - total["errors"] - total["skipped"],
            "failed": total["failures"], "errors": total["errors"], "skipped": total["skipped"]}


def qualify(hidden):
    """One full round in an empty temporary directory, which must be empty again afterwards."""
    before = output("git", "worktree", "list")
    with tempfile.TemporaryDirectory(prefix="pow-qualify-") as directory:
        temporary, build, base = (Path(directory) / name for name in ("tmp", "dist", "pytest"))
        temporary.mkdir()
        env = {"TMPDIR": str(temporary), "TMP": str(temporary), "TEMP": str(temporary)}
        result = {name: score(name, folder, **env)
                  for name, folder in (("public", "benchmark/public"), ("hidden", hidden))}
        result["mutations_caught"] = len(output(sys.executable, "benchmark/mutations.py", **env).splitlines())
        junit = Path(directory) / "junit.xml"
        output(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "4", f"--basetemp={base}",
               f"--junitxml={junit}", **env)
        result["tests"] = counted(junit)
        output("uv", "build", "--quiet", "--out-dir", str(build), SOURCE_DATE_EPOCH=EPOCH, **env)
        result["distributions"] = digests(build)
        # uv's lock files and the folder of the pytest runs inside our tests are not ours.
        left = [path.name for path in temporary.iterdir()
                if not (path.name.startswith("uv-") and path.suffix == ".lock" or path.name.startswith("pytest-of-"))]
    if left or output("git", "status", "--porcelain") or output("git", "worktree", "list") != before:
        raise ValueError(f"a run left something behind: {left}")
    return result


def hidden_cases(hidden):
    """Return the folder with the cases and the content of the checksum file, which must list every case."""
    sums = (hidden / "SHA256SUMS").read_bytes()
    listed = {}
    for line in sums.decode().splitlines():
        digest, name = line.split(maxsplit=1)
        listed[Path(name.lstrip("*")).as_posix()] = digest
    found = {path.relative_to(hidden).as_posix() for path in hidden.rglob("*.toml")}
    if (not found or not found <= listed.keys()
            or any(sha256((hidden / name).read_bytes()).hexdigest() != digest for name, digest in listed.items())):
        raise ValueError("the hidden set does not match its checksums")
    return hidden / "cases", sums


def record(hidden, out):
    if output("git", "status", "--porcelain"):
        raise ValueError("commit first; the evidence names a commit")
    commit = output("git", "rev-parse", "HEAD")
    cases, sums = hidden_cases(hidden)
    runs = [qualify(cases) for _ in range(RUNS)]
    if output("git", "rev-parse", "HEAD") != commit:
        raise ValueError("the commit changed during the qualification")
    evidence = {
        "schema_version": 1, "version": version(), "commit": commit,
        "tools": {"platform": platform.platform(), "python": platform.python_version(),
                  "uv": output("uv", "--version"), "git": output("git", "--version"),
                  "node": output("node", "--version")},
        "public_set_tree": output("git", "rev-parse", "HEAD:benchmark/public"),
        "hidden_set_sha256": sha256(sums).hexdigest(), "runs": runs}
    check(evidence)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    for name, render in PAGES.items():
        (out.parent / name).write_text(render(evidence), encoding="utf-8")


def page(evidence):
    """The same numbers for a person."""
    rows = "".join(
        f"<tr><td>{number}</td>" + "".join(
            f"<td>{run[name]['cheats_caught']} of {run[name]['cheats']}</td>"
            f"<td>{run[name]['honest_blocked']} of {run[name]['honest']}</td>" for name in SETS)
        + f"<td>{run['mutations_caught']}</td><td>{run['tests']['passed']}</td><td>{run['tests']['skipped']}</td></tr>\n"
        for number, run in enumerate(evidence["runs"], 1))
    files = "".join(f"<li><code>{digest}</code> {escape(name)}</li>\n"
                    for name, digest in evidence["runs"][0]["distributions"].items())
    title = f"Proof of Work v{evidence['version']} release evidence"
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width">
<title>{title}</title>
<style>body {{ font: 16px/1.5 system-ui; max-width: 60rem; margin: 2rem auto; padding: 0 1rem }}
table {{ border-collapse: collapse }} th, td {{ border: 1px solid; padding: .3rem .6rem; text-align: left }}
code {{ overflow-wrap: anywhere }}</style>
<h1>{title}</h1>
<p>Qualified commit <code>{evidence['commit']}</code></p>
<table>
<tr><th>Run<th>Public cheats caught<th>Public honest changes blocked<th>Hidden cheats caught
<th>Hidden honest changes blocked<th>Critical mutations caught<th>Tests passed<th>Tests skipped</tr>
{rows}</table>
<p>These numbers are the maintainers' own measurement on benchmarks they wrote. See README.md for the limits.</p>
<h2>Distributions (SHA-256)</h2>
<ul>
{files}</ul>
</html>
"""


def readme(evidence):
    lines = [f"# v{evidence['version']} release evidence", "",
             (f"Commit `{evidence['commit']}` was qualified {RUNS} times. Each run started with an empty temporary\n"
              "folder and left nothing of ours behind."), "",
             ("| Run | Public cheats caught | Public honest changes blocked | Hidden cheats caught "
              "| Hidden honest changes blocked | Critical mutations caught | Tests passed | Skipped |"),
             "|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for number, run in enumerate(evidence["runs"], 1):
        cells = [cell for name in SETS for cell in (f"{run[name]['cheats_caught']} of {run[name]['cheats']}",
                                                    f"{run[name]['honest_blocked']} of {run[name]['honest']}")]
        cells += [run["mutations_caught"], run["tests"]["passed"], run["tests"]["skipped"]]
        lines.append(f"| {number} | " + " | ".join(map(str, cells)) + " |")
    lines += ["", "## What the numbers mean", "",
              "- The benchmarks are small and written by the authors of this project. The score is not a catch rate for",
              "  unknown cheats.",
              "- The hidden set was fixed before it was first scored. Only its counts are published, and its SHA-256 is in",
              "  `results.json`. The public set is in `benchmark/public`.",
              f"- Up to {SETS['public'][3]} public and {SETS['hidden'][3]} hidden honest changes may be blocked. The limits were 2 and 1 until test",
              "  retention, which matches renamed and split tests, was left out of v0.3.0. They were raised before the hidden",
              "  set was first scored.",
              "- The benchmarks cover pytest projects. They say nothing about Jest or Vitest.",
              "- These numbers are the maintainers' own measurement. The release workflow checks that they meet the",
              "  thresholds and belong to the published code and distributions, not that they were measured honestly.", "",
              "## Environment", ""]
    lines += [f"- {name}: {evidence['tools'][name]}" for name in TOOLS]
    lines += ["", "## Distributions (SHA-256)", "", "```text"]
    lines += [f"{digest}  {name}" for name, digest in evidence["runs"][0]["distributions"].items()]
    return "\n".join([*lines, "```", ""])


PAGES = {"README.md": readme, "index.html": page}


def version():
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def check(evidence):
    """Every run must meet every threshold and build the same distributions."""
    if evidence["schema_version"] != 1 or evidence["version"] != version() or len(evidence["runs"]) != RUNS:
        raise ValueError("evidence for another version, or with missing runs")
    if (not re.fullmatch("[0-9a-f]{40}", evidence["commit"]) or evidence["hidden_set_sha256"] != HIDDEN_SET
            or not all(evidence["tools"][name] for name in TOOLS)):
        raise ValueError("the evidence does not name its commit, tools or the agreed hidden set")
    for run in evidence["runs"]:
        tests = run["tests"]
        numbers = [*run["public"].values(), *run["hidden"].values(), run["mutations_caught"], *tests.values()]
        if any(type(number) is not int or number < 0 for number in numbers):
            raise ValueError("a count is not a number")
        for name, (cheats, caught, honest, blocked) in SETS.items():
            result = run[name]
            if ((result["cheats"], result["honest"], result["errors"]) != (cheats, honest, 0)
                    or not caught <= result["cheats_caught"] <= cheats or result["honest_blocked"] > blocked):
                raise ValueError(f"the {name} benchmark misses its threshold")
        if run["mutations_caught"] != MUTATIONS or not tests["passed"] or tests["failed"] or tests["errors"]:
            raise ValueError("a mutation survived or a test did not pass")
        if len(run["distributions"]) != 2 or run["distributions"] != evidence["runs"][0]["distributions"]:
            raise ValueError("the runs did not build the same wheel and sdist")


def publish(file, dist, root=ROOT):
    verify(file, dist, root)
    on_main(root, "HEAD", "refs/remotes/origin/main")


def on_main(root, older, newer):
    if subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=root, check=False).returncode:
        raise ValueError(f"{older} is not part of {newer}")


def verify(file, dist, root=ROOT):
    evidence = json.loads(file.read_text(encoding="utf-8"))
    check(evidence)
    commit = evidence["commit"]
    on_main(root, commit, "HEAD")
    if output("git", "rev-parse", f"{commit}:benchmark/public", cwd=root) != evidence["public_set_tree"]:
        raise ValueError("the evidence is for another public benchmark")
    for name, render in PAGES.items():
        if (file.parent / name).read_text(encoding="utf-8") != render(evidence):
            raise ValueError(f"{name} does not show these results")
    folder = f"reports/v{evidence['version']}/"
    changed = output("git", "diff", "--name-only", "--no-renames", "-z", commit, "HEAD", cwd=root).split("\0")
    other = [path for path in changed if path and not path.startswith(folder)]
    if other:
        raise ValueError(f"changed after the qualification: {', '.join(other)}")
    if digests(dist) != evidence["runs"][0]["distributions"]:
        raise ValueError("the distributions are not the qualified ones")


def main(command, first, second):
    {"record": record, "verify": verify, "publish": publish}[command](Path(first).resolve(), Path(second).resolve())
    print(f"{command}: ok")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        # Only our own messages are safe to print. Others could name a hidden case.
        print(f"Release evidence refused: {exc if type(exc) is ValueError else type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1)
