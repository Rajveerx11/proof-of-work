"""Which test runner a package.json test script starts, and with which settings.

Scripts are read, never run. They can call other scripts (`npm run unit -- --config x`, `run-s test:*`), and
package managers add the arguments to the text of the script they call, so this does the same with words.

This follows the common forms only. Anything else that could change which suite runs raises UnknownScript, because
a guess could measure a passing suite while the project's own test command fails.
"""
from __future__ import annotations

import re
from posixpath import join, normpath

RUNNERS = ("vitest", "jest")
_WORD = re.compile(r"""(?:"(?:[^"\\]|\\.)*"|'[^']*'|[^\s"'&|;()])+|[&|;()]+""")
_QUOTED = re.compile(r""""((?:[^"\\]|\\.)*)"|'([^']*)'""")
_RUNNER = re.compile(r"(?:.*[/\\])?(vitest|jest)(?:@.*|\.[cm]?js|\.cmd)?")
_MANAGERS = {"npm", "pnpm", "yarn", "bun", "node"}
_LISTS = {"run-s", "run-p", "npm-run-all", "npm-run-all2"}  # each word is a script
_RUN = re.compile(r"(?:npm|pnpm|yarn|bun|node):(?=\S)|((?:npm|pnpm|yarn|bun) run |node --run )")  # in concurrently
_SCRIPT_NAME = re.compile(r"[\w-]+(?::[a-z][\w-]*)+")
# Launcher options whose next word is a value. In npm-run-all, -p, -s, -n, -l and -c take none.
_LIST_VALUES = {"--max-parallel", "--npm-path"}
_CONCURRENTLY_VALUES = {"-n", "--names", "-c", "--prefix-colors", "-p", "--prefix", "-m", "--max-processes",
                        "-l", "--prefix-length", "-s", "--success", "-t", "--timestamp-format",
                        "--restart-tries", "--restart-after", "--hide", "--name-separator", "--kill-signal"}
# With these a package manager looks for the script in another package.
_ELSEWHERE = {"--prefix", "-C", "--dir", "--cwd", "--filter", "-F", "-w", "--workspace", "-ws", "--workspaces",
              "workspace", "workspaces", "-r", "--recursive"}
# These decide which suite runs. Other options, such as a file name, only make it smaller.
_OPTIONS = ("--config", "--root", "--rootDir", "--workspace", "--environment", "--env", "-c", "-r")


class UnknownScript(ValueError):
    """It is not certain which suite the test script runs."""


def _split(text: str) -> list[list[str]]:
    """The commands of a shell text, as words without their quotes. A subshell starts with ["("], ends with [")"]."""
    commands: list[list[str]] = [[]]
    for word in _WORD.findall(text):
        if word[0] in "&|;()":
            commands += [[mark] for mark in word if mark in "()"]
            commands.append([])
        else:
            commands[-1].append(_QUOTED.sub(lambda m: (m[1] or "").replace('\\"', '"') or m[2] or "", word))
    return [command for command in commands if command]


def _matching(text: str, scripts: dict, star: str) -> list[str]:
    """Replace a name with wildcards by the scripts it stands for. The words after the name stay."""
    name, space, arguments = text.partition(" ")
    if not re.search(r"[*?!{(\[]", name):
        return [text]
    simple = re.fullmatch(r"([\w:.-]*)(\*\*?)([\w:.-]*)", name)
    if not simple or simple[2] == "**" and (simple[3] or star == ".*"):
        raise UnknownScript(f"`{name}` can stand for different scripts")
    pattern = re.escape(simple[1]) + (star if simple[2] == "*" else ".*") + re.escape(simple[3])
    return [script + space + arguments for script in scripts if re.fullmatch(pattern, script)] or [text]


def _launched(word: str, rest: list[str], scripts: dict) -> list[str] | None:
    """The commands that a launcher such as concurrently starts. None when the word is not a launcher."""
    if word not in (*_LISTS, "concurrently", "start-server-and-test"):
        return None
    if "--" in rest:  # the words after it fill placeholders
        if word == "concurrently" or any("{" in text for text in rest):
            raise UnknownScript(f"`{word}` passes arguments on")
        rest = rest[:rest.index("--")]
    values = _LIST_VALUES if word in _LISTS else _CONCURRENTLY_VALUES if word == "concurrently" else set()
    texts = [text for before, text in zip(["", *rest], rest, strict=False)
             if text.strip() and text[0] != "-" and before not in values]
    if word in _LISTS:  # its * stops at a colon
        return ["npm run " + name for text in texts for name in _matching(text, scripts, "[^:]*")]
    if word == "concurrently":
        found = []
        for text in texts:
            start = _RUN.match(text)
            found += [(start[1] or "npm run ") + name for name in _matching(text[start.end():], scripts, ".*")
                      ] if start else [text]
        return found
    # This one takes scripts and commands. A missing script would be started as a command, and fail.
    return ["npm run " + text if text in scripts or _SCRIPT_NAME.fullmatch(text) else text for text in texts]


def _script(manager: str, words: list[str]) -> tuple[str, list[str], bool] | None:
    """The script a package manager is asked for, its arguments, and whether only a script here can answer.

    None when it is asked for something else, and an empty name when it may look in another package.
    """
    explicit = manager == "node"
    rest = words
    while rest and (rest[0] in ("run", "run-script") or rest[0].startswith("-")):
        explicit = explicit or rest[0][0] != "-"
        rest = rest[1:]
    own = rest[:rest.index("--")] if "--" in rest else rest
    options = words[:len(words) - len(rest)] + (own if manager == "npm" else [])
    if any(word.partition("=")[0] in _ELSEWHERE for word in options + own[:1]):
        return "", [], False
    if not rest or not explicit and rest[0] in ("exec", "x", "dlx", "ci", "i", "install"):
        return None
    name, arguments = rest[0], rest[1:]
    if not explicit and manager == "npm":
        name = {"t": "test", "tst": "test"}.get(name, name)
        if name not in ("test", "start", "stop", "restart"):
            return "", [], False
    if not explicit and (manager, name) == ("bun", "test"):  # Bun's own runner
        return "", [], False
    if manager in ("npm", "node"):  # they keep the options before -- for themselves
        lost, arguments = own[1:], [word for word in own[1:] if not word.startswith("-")] + rest[len(own) + 1:]
    else:  # their versions differ in what they do with --
        lost = rest[len(own):]
    if any(word.partition("=")[0] in _OPTIONS for word in lost):
        raise UnknownScript(f"`{manager} {' '.join(words)}` may not pass its options on")
    # Yarn and Bun also run installed programs this way, but those have no colon in their names.
    required = (":" in name or explicit and manager not in ("yarn", "bun")) and "--if-present" not in options
    return name, arguments, required


def _starts(scripts: dict, commands: list[list[str]], unclear: list[str], done: set, parents: tuple, folder: str = "."):
    """Every runner that the commands start, with its settings.

    A script that must be here and is not makes the whole test script fail, so it is an error even when another
    command starts a runner. `unclear` collects the calls that lead to another package or program.
    """
    if len(parents) > 20:
        raise UnknownScript("the scripts call each other without end")
    outer = []
    for command in commands:
        text = " ".join(command)
        if command == ["("]:
            outer.append(folder)
        elif command == [")"]:
            folder = outer.pop() if outer else folder
        elif command[0] in ("cd", "pushd", "popd"):
            if command[0] != "cd" or len(command) != 2 or not re.fullmatch(r"[\w.][\w./\\-]*", command[1]):
                raise UnknownScript(f"`{text}` can lead anywhere")
            folder = normpath(join(folder, command[1].replace("\\", "/")))
        if command[0] in ("(", ")", "cd", "echo", "printf"):
            continue
        for index, word in enumerate(command):
            before, rest = command[:index], command[index + 1:]
            match, texts = _RUNNER.fullmatch(word), _launched(word, rest, scripts)
            call = None
            if word in _MANAGERS and (word != "node" or rest[:1] == ["--run"]):
                call = _script(word, rest)
            if (match or texts or call) and folder != "." or call and not call[0]:
                # Another package. It may also be this one: pnpm -r covers both, and --prefix can be a dot.
                for name in {*rest} & {*scripts} - {parent[0] for parent in parents}:
                    if any(True for _ in _starts(scripts, _split(scripts[name]), [], set(), (*parents, (name,)))):
                        raise UnknownScript(f"`{text}` may also run the script here")
                unclear.append(text)
                break
            if match:
                yield match[1], _settings(rest[1:] if "npm" in before and "--" not in before and rest[:1] == ["--"] else rest)
                break
            if texts is not None:
                for started in texts:
                    yield from _starts(scripts, _split(started), unclear, done, parents)
                break
            if " " in word:  # bash -c "..."
                yield from _starts(scripts, _split(word), unclear, done, parents, folder)
            if not call:
                continue
            name, arguments, required = call
            called = (name, *arguments)
            if name in scripts:
                if called in parents:
                    raise UnknownScript(f"`{text}` calls itself")
                if called not in done:
                    script = _split(scripts[name]) or [[""]]
                    script[-1] += arguments
                    yield from _starts(scripts, script, unclear, done, (*parents, called))
                    done.add(called)
                break
            if required:
                raise UnknownScript(f"`{text}` needs a script that is not here")
            unclear.append(text)


def _settings(words: list[str]) -> tuple[str, ...]:
    found: list[str] = []
    if "--" in words:  # a runner takes the words after it for file names
        words, names = words[:words.index("--")], words[words.index("--"):]
        if any(word.partition("=")[0] in _OPTIONS for word in names):
            raise UnknownScript("an option after -- does not reach the runner")
    for index, word in enumerate(words):
        option, equals, value = word.partition("=")
        if option in _OPTIONS and (equals or index + 1 < len(words)):
            found += [option, value if equals else words[index + 1]]
    return tuple(found)


def started(scripts: dict) -> dict[str, list[tuple[str, ...]]]:
    """Each runner that the test script starts, with the settings of every different start."""
    found: dict[str, set] = {}
    unclear: list[str] = []
    for name, settings in _starts(scripts, _split(scripts.get("test", "")), unclear, set(), (("test",),)):
        found.setdefault(name, set()).add(settings)
    if unclear and not found:
        raise UnknownScript(f"`{unclear[-1]}` does not lead to a suite here")
    return {name: sorted(found[name]) for name in RUNNERS if name in found}


def named(scripts: dict) -> list[str]:
    """The runners that any script starts."""
    words = [match[1] for text in scripts.values() for command in _split(text) for word in command
             if (match := _RUNNER.fullmatch(word))]
    return [name for name in RUNNERS if name in words]
