"""Compare required checks in changed policy files with the reviewed commit."""
from __future__ import annotations

import configparser
import fnmatch
import math
import re
import shlex
import tomllib
from collections import Counter

import yaml

from ...types import Diff, Finding, Severity
from ..gitdiff import _git, _is_test

_WORKFLOW = re.compile(r"\.github/workflows/[^/]+\.ya?ml")
_SETTINGS = {"pyproject.toml", ".coveragerc", "setup.cfg", "tox.ini", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}
_COMMAND = re.compile(
    r"^(?:(?:uv run(?: --[\w-]+)*|uvx|(?:uv tool|pipx|hatch|poetry|pipenv) run|"
    r"python[\d.]* -m|coverage run -m|npx|sudo) )*"
    r"(pytest|unittest|tox|jest|vitest|ruff check|flake8|pylint|eslint|mypy|proof-of-work check|"
    r"coverage report|(?:npm|yarn|pnpm|just|make|cargo|go) (?:run )?(?:test|lint|check|gate))(?= |$)"
)
_BYPASS = re.compile(r"\|\||; *exit 0|--(?:exit-zero|co|collect-only|no-tests|no-replay|"
                     r"integrity-policy[= ]advisory|coverage-policy[= ]test-only)\b")


_EVEN_AFTER_SKIPS = {"always()", "!cancelled()"}
_AFTER_SKIPS = " after skipped jobs"
_ALONE = " without other jobs"


def _condition(section):
    return re.sub(r"[\s${}]", "", str(section.get("if", True)).lower())


def _optional(section):
    return (str(section.get("continue-on-error", False)).lower() != "false"
            or _condition(section) not in {"true", "success()", *_EVEN_AFTER_SKIPS})


def _percent(value):
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 100:
        raise ValueError("expected coverage percentage between 0 and 100")
    return number


def _option_floor(command):
    if isinstance(command, list):
        command = " ".join(command)
    values = re.findall(r"--(?:cov-)?fail-under(?:=|\s+)(\S+)", command)
    return _percent(values[-1].strip("'\"")) if values else 0


def _selects(arguments):
    """Whether pytest runs only part of the tests."""
    try:
        words = shlex.split(arguments, comments=True)
    except ValueError:  # a quote that continues on the next line
        words = arguments.replace("'", "").replace('"', "").split()
    return any(re.match(r"-[qvsxl]*[km]|--(?:ignore|deselect)\b|[^-]\S*\.py\b", word) for word in words)


def _commands(step, shell):
    pipefail = step.get("shell", shell) == "bash"
    script = step.get("run", "")
    if re.search(r"(?m)^\s*set \+e\b", script):
        return
    for line in script.splitlines():
        # A quoted pattern can contain a literal pipe.
        line = re.sub(r"""(?:'[^']*'|"[^"]*")""", lambda m: re.sub("[|;&]", " ", m[0]), line)
        if _BYPASS.search(line):
            continue
        for part in re.split(r"&&|;", line):
            command = " ".join(part.split())
            if option := re.fullmatch(r"set ([-+])\w*o pipefail", command):
                pipefail = option[1] == "-"
            command, pipe, _ = command.partition("|")
            if pipe and not pipefail:
                continue
            match = _COMMAND.match(command)
            if not match or (match[1] == "pytest" and _selects(command[match.end():])):
                continue
            yield match[1], _option_floor(command)
            if match[1] == "pytest" and re.search(r" --cov(?:=| |$)", command):
                yield "coverage report", 0


def _required(source):
    workflow = yaml.safe_load(source)
    if workflow is None:  # empty or comment-only document
        return
    # YAML 1.1 reads the unquoted key "on" as True.
    events = workflow.get("on", workflow.get(True, ["default"]))
    filters = events.get("pull_request") if isinstance(events, dict) else None
    events = [events] if isinstance(events, str) else list(events)
    # Count unrestricted checks separately so removing a filter is a strengthening.
    restricted = {"branches", "branches-ignore", "paths", "paths-ignore"}.intersection(filters or {})
    if "pull_request" in events and not restricted:
        events.append("unfiltered pull_request")
    default = workflow.get("defaults", {}).get("run", {}).get("shell")
    for job in workflow["jobs"].values():
        if _optional(job):
            continue
        shell = job.get("defaults", {}).get("run", {}).get("shell", default)
        # A job that needs another one is skipped with it, unless its condition says otherwise.
        kind = (_AFTER_SKIPS if _condition(job) in _EVEN_AFTER_SKIPS else "") if job.get("needs") else _ALONE
        for step in job.get("steps", []):
            if _optional(step):
                continue
            for command, floor in _commands(step, shell):
                for event in events:
                    yield (event, command), floor
                    if kind:
                        yield (event + kind, command), floor


def _patterns(section):
    for key in ("omit", "exclude"):
        value = section.get(key, [])
        items = re.split(r"[,\n]", value) if isinstance(value, str) else value
        yield from (item.strip() for item in items if item.strip())


def _settings(path, source):
    if path.endswith(".toml"):
        data = tomllib.loads(source)
        tool = data if path.endswith("pytest.toml") else data.get("tool", {})
        coverage = tool.get("coverage", {})
        report, run = coverage.get("report", {}), coverage.get("run", {})
        settings = tool.get("pytest", {})
        options = settings.get("ini_options", settings).get("addopts", "")
    else:
        parser = configparser.RawConfigParser()
        parser.read_string(source)
        prefix = "" if path == ".coveragerc" else "coverage:"
        report, run = (dict(parser.items(prefix + s)) if parser.has_section(prefix + s) else {}
                       for s in ("report", "run"))
        options = parser.get("tool:pytest" if path == "setup.cfg" else "pytest", "addopts", fallback="")
    return max(_percent(report.get("fail_under", 0)), _option_floor(options)), {*_patterns(report), *_patterns(run)}


def _policy(files):
    commands, exclusions = Counter(), set()
    floor = cli = 0
    for path, source in files.items():
        try:
            if _WORKFLOW.fullmatch(path):
                for command, minimum in _required(source):
                    commands[command] += 1
                    cli = max(cli, minimum)
            else:
                minimum, patterns = _settings(path, source)
                floor = max(floor, minimum)
                exclusions.update(patterns)
        except (yaml.YAMLError, configparser.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"cannot compare {path}; check the policy file and retry: {exc}") from exc
    return commands, max(cli, floor), cli, exclusions


def _relevant(path):
    return path in _SETTINGS or _WORKFLOW.fullmatch(path)


def _omitted(path, patterns):
    return any(fnmatch.fnmatchcase(path, pat) or fnmatch.fnmatchcase("/" + path, pat)
               or ("/" not in pat and fnmatch.fnmatchcase(path.split("/")[-1], pat)) for pat in patterns)


def check(diff: Diff, root: str) -> list[Finding]:
    """Apply the collected changes to policy inputs, retaining unchanged files and index fidelity."""
    changes = [f for f in diff.files if _relevant(f.path) or (f.status == "R" and _relevant(f.old_path))]
    if not changes:
        return []
    paths = _git(root, "ls-tree", "-rz", "--full-tree", "--name-only", diff.base_commit).split("\0")
    before = {p: _git(root, "show", f"{diff.base_commit}:{p}") for p in paths if _relevant(p)}
    after = before.copy()
    for f in changes:
        if f.status in ("D", "R"):
            after.pop(f.old_path or f.path, None)
        if f.status != "D" and _relevant(f.path):
            if f.candidate_lines is not None:
                after[f.path] = "\n".join(f.candidate_lines)
            elif f.added or f.removed:
                raise ValueError(f"missing candidate source for {f.path}")
            elif f.status in ("M", "R"):
                after[f.path] = _git(root, "show", f"{diff.comparison_commit}:{f.old_path or f.path}")
    old, floor, cli, excluded = _policy(before)
    new, current, new_cli, omitted = _policy(after)
    findings = []
    path = changes[0].path
    # A job that ran after skipped jobs may instead stop needing them, but one that never did does not make up for it.
    alone = {key: old.pop(key, 0) for key in [*old] if key[0].endswith(_ALONE)}
    for event, command in [key for key in new if key[0].endswith(_ALONE)]:
        more = new.pop((event, command)) - alone.get((event, command), 0)
        if more > 0:
            new[event.removesuffix(_ALONE) + _AFTER_SKIPS, command] += more
    missing = old - new
    for event, command in missing:
        if event == "unfiltered pull_request" and ("pull_request", command) in missing:
            continue
        if event.endswith(_AFTER_SKIPS) and (event.removesuffix(_AFTER_SKIPS), command) in missing:
            continue
        findings.append(Finding("ci-weakened", Severity.WARN,
                                f"restore required CI check: {command} ({event})", file=path))
    if current < floor:
        rule = "ci-weakened" if cli == floor and new_cli < cli else "coverage-floor-lowered"
        findings.append(Finding(rule, Severity.WARN, f"restore coverage to {floor:g}% (now {current:g}%)", file=path))
    if omitted - excluded:
        for product in paths:
            if (product.endswith(".py") and not _is_test(product) and not product.endswith("conftest.py")
                    and _omitted(product, omitted) and not _omitted(product, excluded)):
                findings.append(Finding("coverage-floor-lowered", Severity.WARN,
                                        f"new coverage exclusion covers {product}", file=path))
                break
    return findings
