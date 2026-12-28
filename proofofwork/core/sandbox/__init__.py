"""Explicit execution backends; local subprocesses are trusted, not isolation.

Docker is an experimental, opt-in Linux backend for reviewed, metadata-free snapshots.
Backend errors never fall back to local execution.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass
class RunOutput:
    code: int
    stdout: str
    stderr: str
    timed_out: bool = False


class Sandbox(Protocol):
    name: str

    def run(self, cmd: list[str], cwd: str, env: dict | None = None,
            timeout: int = 600) -> RunOutput: ...


class SandboxError(RuntimeError):
    """Backend unavailable, unsafe input, or disposal not confirmed."""


class IncompleteCommand(SandboxError):
    """Retain the process result for callers that report individual suite outcomes."""

    def __init__(self, message: str, output: RunOutput):
        super().__init__(message)
        self.output = output


def get_sandbox(kind: str = "local", *, image: str | None = None) -> Sandbox:
    if kind == "local":
        if image is not None:
            raise ValueError("image is only supported by the explicitly selected Docker backend")
        from .local import LocalSandbox
        return LocalSandbox()
    if kind == "docker":
        from .docker import DockerSandbox
        return DockerSandbox(image)
    raise ValueError(f"unknown sandbox {kind!r}; choose 'local' or 'docker'")


class RequiredCommands:
    """Prevent a cut-off probe, test or report becoming an ordinary runner result."""

    name = "local"

    def __init__(self):
        self.sandbox = get_sandbox(self.name)

    def run(self, *args, **kwargs) -> RunOutput:
        from .. import budget

        budget.checkpoint()
        output = self.sandbox.run(*args, **kwargs)
        budget.checkpoint()
        if output.timed_out:
            raise IncompleteCommand("required command timed out; check slow tests and rerun: "
                                    + (output.stdout + output.stderr)[-2000:], output)
        if type(output.code) is not int or output.code < 0:
            raise IncompleteCommand("required command interrupted; check the test environment and rerun",
                                    output)
        return output
