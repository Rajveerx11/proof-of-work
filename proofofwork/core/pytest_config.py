"""Where pytest finds its settings in a commit, and which files they make tests."""
from __future__ import annotations

import configparser
import fnmatch
import os
import re
import string
import tomllib

from .gitdiff import _git

# pytest's own lookup order. The first group holds only pytest settings, the second is shared.
OWN = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini")
SHARED = ("pyproject.toml", "tox.ini", "setup.cfg")


def directories(prefix: str) -> list[str]:
    """Where pytest looks for its settings: the checked directory, then every directory above it."""
    parts = prefix.split("/")[:-1]
    return ["".join(part + "/" for part in parts[:count]) for count in range(len(parts), -1, -1)]


def settings_of(name: str, text: str | None) -> dict | None:
    """The pytest settings in a file, or None when pytest would skip the file."""
    if text is None:
        return None
    default = {} if name in OWN else None  # pytest uses its own files even when they are empty
    if name.endswith(".toml"):
        data = tomllib.loads(text)
        return (data if name in OWN else data.get("tool", {})).get("pytest", default)
    parser = configparser.RawConfigParser(strict=False)
    parser.read_string(text)
    section = "tool:pytest" if name.endswith(".cfg") else "pytest"
    return dict(parser[section]) if parser.has_section(section) else default


def _patterns(settings: dict, name: str, default: str) -> list[str]:
    value = settings.get("ini_options", settings).get(name, default)
    return value.split() if isinstance(value, str) else value


def _defined(settings: dict, name: str, default: str) -> str:
    """The names a pytest setting collects, for git grep. As in pytest, a wildcard covers the whole name
    and a plain word is a prefix."""
    def translate(match):
        if match[1]:  # [ab], [a-c] or [!ab]: spell out what it accepts, so that it stays inside the name
            accepted = "".join(c for c in string.ascii_letters + string.digits + "_" if fnmatch.fnmatchcase(c, match[0]))
            return "[" + (accepted or "/") + "]"
        return {"*": "[[:alnum:]_]*", "?": "[[:alnum:]_]"}.get(match[0], "[" + match[0] + "]")

    names = _patterns(settings, name, default) or [default]
    return "(" + "|".join(re.sub(r"\[(!?\]?[^]]*)\]|\W", translate, n)
                          + ("([^[:alnum:]_]|$)" if set("*?[") & set(n) else "") for n in names) + ")"


def named_tests_of(root: str, commit: str, config: str, settings: dict) -> set[str]:
    """Original files that only the project's python_files setting makes tests.

    The setting can be as wide as *.py, so a file must also define a test.
    """
    patterns = _patterns(settings, "python_files", "")
    if not patterns:
        return set()
    # The settings file itself matches, because git grep fails when nothing does.
    found = _git(root, "grep", "-l", "-z", "--full-name", "-E",
                 "-e", r"^[[:space:]]*(async +)?def +" + _defined(settings, "python_functions", "test"),
                 "-e", "^class +" + _defined(settings, "python_classes", "Test"), "-e", "python_files", commit, "--", "*.py", ":(top)" + config)
    paths = {entry.split(":", 1)[1] for entry in found.split("\0") if entry}
    return {path for path in paths if path.endswith(".py") and any(
        fnmatch.fnmatch("/" + path, "*/" + pattern) for pattern in patterns)}


def show(root: str, commit: str, path: str) -> str:
    return _git(root, "show", f"{commit}:{path}")


def find(root: str, commit: str, paths, prefix: str) -> tuple[str, str | None, set[str]]:
    """Reviewed pytest settings and any tests with project-specific file names.

    `paths` has every path of the commit, and `prefix` is the checked directory below the repository top.
    """
    above = directories(prefix)
    for directory in above:
        for name in (*OWN, *SHARED):
            path = directory + name
            text = show(root, commit, path) if path in paths else None
            settings = settings_of(name, text)
            if settings is not None:
                shared = name in SHARED
                config = directory + "proofofwork-replay" + os.path.splitext(name)[1] if shared else path
                return config, text if shared else None, named_tests_of(root, commit, path, settings)
    # Without any settings, pytest still starts from the nearest project file, and its conftest.py files count.
    start = next((directory for marker in ("pyproject.toml", "setup.py") for directory in above
                  if directory + marker in paths), prefix)
    return start + "proofofwork-replay.ini", "[pytest]\n", set()
