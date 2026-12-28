"""Trusted-local subprocess executor, NOT a security sandbox.

Commands inherit the host environment, except for the variables Git sets for hooks, and can access
host files and network. Keep this
backend for reviewed code only; snapshot fidelity does not provide containment.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from contextlib import contextmanager

from .. import budget
from ..gitdiff import without_repository
from . import RunOutput, SandboxError
from ._windows import _WindowsJob, _wrapper_python_executable

_TAIL_BYTES = 64 * 1024
# The isolated interpreter cannot launch the command until assigned to the job.
_WINDOWS_LAUNCH = """
import subprocess, sys
if sys.stdin.buffer.read(1) != b'1':
    raise SystemExit(125)
try:
    code = subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL)
except OSError as exc:
    print("proof-of-work launch failed:", exc, file=sys.stderr)
    raise SystemExit(127)
raise SystemExit(code)
"""


@contextmanager
def _interrupt_guard():
    """Defer cancellation until the command tree is gone, even during Popen."""
    if threading.current_thread() is not threading.main_thread():
        yield lambda: False
        return
    signals = ((signal.SIGINT, signal.SIGBREAK) if os.name == "nt" else
               (signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
    pending = None

    def record(signum, _frame):
        nonlocal pending
        if pending is None:
            pending = signum

    previous = {}
    try:
        for sig in signals:
            if signal.getsignal(sig) != signal.SIG_IGN:
                previous[sig] = signal.signal(sig, record)
        yield lambda: pending is not None
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if pending == signal.SIGINT:
            raise KeyboardInterrupt
        if pending is not None:
            if os.name == "nt" and previous[pending] == signal.SIG_DFL:
                # Return the normal console STATUS_CONTROL_C_EXIT as a signed int.
                raise SystemExit(0xC000013A - 2**32)
            signal.raise_signal(pending)


class _Tail(threading.Thread):
    """Drain continuously. A descendant keeping a pipe open must never block exit."""

    def __init__(self, pipe):
        super().__init__(daemon=True)
        self.pipe = pipe
        self.data = bytearray()
        self.complete = False

    def run(self):
        try:
            with self.pipe:
                while chunk := self.pipe.read1(32768):
                    self.data.extend(chunk)
                    del self.data[:-_TAIL_BYTES]
            self.complete = True
        except OSError:
            self.complete = False

    def text(self):
        if self.is_alive() or not self.complete:
            raise SandboxError("incomplete command output; check background processes and rerun")
        return self.data.decode("utf-8", errors="replace")


class LocalSandbox:
    name = "local"

    def run(self, cmd: list[str], cwd: str, env: dict | None = None,
            timeout: int = 600) -> RunOutput:
        with _interrupt_guard() as interrupted:
            return self._run(cmd, cwd, env, timeout, interrupted)

    def _run(self, cmd, cwd, env, timeout, interrupted):
        end = time.monotonic() + budget.remaining(timeout)
        options = {"start_new_session": True, "stdin": subprocess.DEVNULL}
        if os.name == "nt":
            cmd = [_wrapper_python_executable(), "-I", "-S", "-c", _WINDOWS_LAUNCH, *cmd]
            options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP, "stdin": subprocess.PIPE}
        job = None
        readers = []
        timed_out = False
        process = subprocess.Popen(cmd, cwd=cwd, env={**without_repository(), **(env or {})},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
        try:
            if os.name == "nt":
                job = _WindowsJob(process)
                with process.stdin:
                    if not interrupted():
                        process.stdin.write(b"1")
            for pipe in (process.stdout, process.stderr):
                reader = _Tail(pipe)
                reader.start()
                readers.append(reader)
            # Windows waits can defer KeyboardInterrupt until their timeout.
            while not interrupted() and process.poll() is None:
                left = end - time.monotonic()
                if left <= 0:
                    timed_out = True
                    break
                try:
                    process.wait(timeout=min(left, 0.1))
                except subprocess.TimeoutExpired:
                    continue
        finally:
            # Kill even after success, before waiting for pipe EOF.
            if job is not None:
                job.close()
            elif os.name == "nt":
                process.kill()  # job assignment failed before launch
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            stop = time.monotonic() + 2
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired as exc:
                raise SandboxError("could not stop process tree; check running tasks and rerun") from exc
            for reader in readers:
                reader.join(timeout=max(0, stop - time.monotonic()))
        stdout, stderr = (reader.text() for reader in readers)
        if os.name == "nt" and process.returncode == 127 and "proof-of-work launch failed:" in stderr:
            raise SandboxError(f"check the installed command and rerun: {stderr}")
        return RunOutput(124 if timed_out else process.returncode, stdout, stderr, timed_out)
