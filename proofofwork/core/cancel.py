"""End a run early without leaving processes, temporary files or Git worktrees behind."""
from __future__ import annotations

import os
import signal
import tempfile
import threading
from contextlib import contextmanager


@contextmanager
def interrupt_guard():
    """Hold back Ctrl+C and termination until the block is done. They then act as if they had just arrived."""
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
        if pending == signal.SIGINT and previous[pending] in (signal.default_int_handler, signal.SIG_DFL):
            raise KeyboardInterrupt
        if pending is not None:
            if os.name == "nt" and previous[pending] == signal.SIG_DFL:
                # Return the normal console STATUS_CONTROL_C_EXIT as a signed int.
                raise SystemExit(0xC000013A - 2**32)
            signal.raise_signal(pending)


@contextmanager
def temporary_directory(prefix: str = "proofofwork-"):
    """Like tempfile.TemporaryDirectory, but a signal cannot interrupt its creation or its removal."""
    directory = None
    try:
        with interrupt_guard():
            directory = tempfile.TemporaryDirectory(prefix=prefix)
        yield directory.name
    finally:
        if directory is not None:
            with interrupt_guard():
                directory.cleanup()


class _Terminated(BaseException):
    pass


@contextmanager
def clean_exit():
    """On SIGTERM or SIGHUP, unwind the clean-up blocks first and then end by that same signal."""
    signals = [] if os.name == "nt" or threading.current_thread() is not threading.main_thread() else [
        sig for sig in (signal.SIGTERM, signal.SIGHUP) if signal.getsignal(sig) == signal.SIG_DFL]
    interrupt = signal.getsignal(signal.SIGINT)

    def stop(signum, _frame):
        for sig in (*signals, signal.SIGINT):
            signal.signal(sig, signal.SIG_IGN)  # already ending
        raise _Terminated(signum)

    for sig in signals:
        signal.signal(sig, stop)
    try:
        yield
    except _Terminated as exc:
        if not signals:
            raise  # the outer block installed the handler, and ends the process
        signal.signal(exc.args[0], signal.SIG_DFL)
        signal.raise_signal(exc.args[0])
    finally:
        for sig in signals:
            signal.signal(sig, signal.SIG_DFL)
        if signals and interrupt is not None:
            signal.signal(signal.SIGINT, interrupt)
