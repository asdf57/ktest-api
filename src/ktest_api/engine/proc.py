"""Cancellation and child processes. A Context ends when something cancels it (SIGINT, the end of a
run), or at its deadline. Then the commands that started under it are killed."""

import datetime
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any


class Canceled(Exception):

    def __init__(self, message: str = "cancelled") -> None:
        super().__init__(message)


class DeadlineExceeded(Exception):

    def __init__(self, message: str = "timed out") -> None:
        super().__init__(message)


class Context:
    """A Context ends when its parent ends, or when cancel() is called. A deadline (time.monotonic)
    also ends it."""

    def __init__(self, parent: "Context | None" = None, deadline: float | None = None) -> None:
        self._event = threading.Event()
        self._reason: Exception | None = None
        self._children: list[Context] = []
        self._lock = threading.Lock()
        self.parent = parent
        self.deadline = deadline
        if parent is not None:
            if parent.deadline is not None and (deadline is None or parent.deadline < deadline):
                self.deadline = parent.deadline
            with parent._lock:
                reason = parent._reason
                if reason is None:
                    parent._children.append(self)
            if reason is not None:  # outside the lock: _cancel takes the lock of the parent
                self._cancel(reason)

    def with_timeout(self, seconds: float) -> "Context":
        return Context(self, time.monotonic() + seconds)

    def child(self) -> "Context":
        return Context(self)

    def cancel(self) -> None:
        self._cancel(Canceled())

    def _cancel(self, reason: Exception) -> None:
        # pylint: disable=protected-access  # the parent and children are Contexts too
        with self._lock:
            if self._reason is not None:
                return
            self._reason = reason
            children = list(self._children)
            self._children.clear()
        self._event.set()
        for c in children:
            c._cancel(reason)
        if self.parent is not None:
            with self.parent._lock:
                if self in self.parent._children:
                    self.parent._children.remove(self)

    def err(self) -> Exception | None:
        if self._reason is not None:
            return self._reason
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self._cancel(DeadlineExceeded())
            return self._reason
        return None

    def remaining(self) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - time.monotonic())

    def sleep(self, seconds: float) -> Exception | None:
        """Wait for `seconds` at most. Return the error of the context if the context ended first."""
        rem = self.remaining()
        wait = seconds if rem is None else min(seconds, rem)
        self._event.wait(wait)
        return self.err()

    def raise_if_done(self) -> None:
        e = self.err()
        if e is not None:
            raise type(e)(str(e))


def background() -> Context:
    return Context()


class Completed:

    def __init__(self, rc: int, stdout: bytes, stderr: bytes, duration: float, killed: bool) -> None:
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr
        self.duration = duration
        self.killed = killed


def _kill(proc: subprocess.Popen[bytes]) -> None:
    """Kill the process group of the command. A child that holds the pipes open also stops, so the
    readers get EOF."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # the group has no process now
    proc.wait()


def _pump(stream: Any, sink: list[bytes], on_line: Callable[[str], None] | None) -> None:
    """Read the stream to its end into `sink`. With on_line, also give each line to on_line."""
    if on_line is None:
        sink.append(stream.read())
        return
    partial = b""
    while True:
        chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
        if not chunk:
            break
        sink.append(chunk)
        partial += chunk
        *lines, partial = partial.split(b"\n")
        for line in lines:
            on_line(line.decode(errors="replace"))
    if partial:
        on_line(partial.decode(errors="replace"))


def _feed(pipe: Any, data: bytes) -> None:
    """Write the data to the stdin pipe of a child, then close it. A child that stopped is not an error."""
    try:
        pipe.write(data)
        pipe.close()
    except (BrokenPipeError, OSError):
        pass


def run_command(ctx: Context,
                args: list[str],
                *,
                stdin: bytes | None = None,
                cwd: str | None = None,
                env: dict[str, str] | None = None,
                on_line: Callable[[str], None] | None = None,
                merge_stderr: bool = False) -> Completed:
    """Run a command until it ends. The command is killed when ctx ends. With on_line, each line of
    stdout and stderr goes to on_line when it arrives. The result also contains the lines."""
    start = time.monotonic()
    proc = subprocess.Popen(args,
                            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
                            cwd=cwd,
                            env=env,
                            start_new_session=True)  # kill() stops the children of the command too
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    threads = [threading.Thread(target=_pump, args=(proc.stdout, out_chunks, on_line), daemon=True)]
    if not merge_stderr:
        threads.append(threading.Thread(target=_pump, args=(proc.stderr, err_chunks, on_line), daemon=True))
    for th in threads:
        th.start()
    if stdin is not None:
        threading.Thread(target=_feed, args=(proc.stdin, stdin), daemon=True).start()
    killed = False
    poll = 0.001  # short commands return in milliseconds: poll fast first, then each 50 ms
    try:
        while True:
            try:
                proc.wait(timeout=poll)
                break
            except subprocess.TimeoutExpired:
                poll = min(poll * 2, 0.05)
                if ctx.err() is not None:
                    _kill(proc)
                    killed = True
                    break
    except BaseException:
        # An exception (for example Cancelled from a signal) stops the wait. The command must also stop.
        _kill(proc)
        raise
    for th in threads:
        th.join()
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()
    return Completed(proc.returncode, b"".join(out_chunks), b"".join(err_chunks), time.monotonic() - start, killed)


def timestamp(fraction: bool = True) -> str:
    """Returns the current time as an RFC 3339 UTC time: 2026-12-07T10:00:00.123456Z. With
    fraction=False, the time has whole seconds."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ" if fraction else "%Y-%m-%dT%H:%M:%SZ")
