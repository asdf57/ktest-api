"""Deadlines and child processes. run_command kills a command that still runs at its deadline."""

import datetime
import os
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any


class Deadline:
    """The time by which a call must end. Deadline() has no limit. Deadline(30) ends 30 seconds from now."""

    def __init__(self, seconds: float | None = None) -> None:
        """Start the deadline: `seconds` from now, or no limit for None. Raises nothing."""
        self.at = None if seconds is None else time.monotonic() + seconds

    def remaining(self) -> float | None:
        """Returns the seconds left (0.0 after the deadline), or None if there is no limit. Raises nothing."""
        return None if self.at is None else max(0.0, self.at - time.monotonic())

    def expired(self) -> bool:
        """Returns True if the deadline is past, False before it or with no limit. Raises nothing."""
        return self.at is not None and time.monotonic() >= self.at

    def capped(self, seconds: float | None) -> "Deadline":
        """Returns a deadline that ends at this deadline or `seconds` from now, whichever comes first.
        None: no cap, the deadline itself. Raises nothing."""
        if seconds is None:
            return self
        cap = Deadline(seconds)
        if self.at is not None and cap.at is not None and self.at < cap.at:
            return self
        return cap

    def sleep(self, seconds: float) -> None:
        """Sleep for `seconds`, but not past the deadline. Raises nothing."""
        rem = self.remaining()
        time.sleep(seconds if rem is None else min(seconds, rem))


class Completed:
    def __init__(self, rc: int, stdout: bytes, stderr: bytes, duration: float, killed: bool) -> None:
        """The result of run_command. killed is True if the deadline killed the command. Raises nothing."""
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr
        self.duration = duration
        self.killed = killed


def _kill(proc: subprocess.Popen[bytes]) -> None:
    """Kill the process group of the command, and wait for the command. A child that holds the pipes open
    also stops, so the readers get EOF. A group that has no process is not an error. Raises nothing."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # the group has no process now
    proc.wait()


# The seconds that run_command waits for the end of the output after the command ends. A process
# outside the process group can hold the pipes open: for example the SSH master of share_connections,
# or a child in its own session. Then the readers stop after this time.
OUTPUT_GRACE = 2.0


def _pump(stream: Any, sink: list[bytes], on_line: Callable[[str], None] | None, stop: threading.Event) -> None:
    """Read the stream into `sink` until its end, or until `stop` is set and no data is ready. With
    on_line, also give each line to on_line. It polls each 0.1 s, so a pipe that a different process
    holds open cannot block it. Raises nothing of its own: an exception of on_line stops the read in its
    thread."""
    fd = stream.fileno()
    poller = select.poll()
    poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
    partial = b""
    while True:
        if not poller.poll(0 if stop.is_set() else 100):
            if stop.is_set():
                break
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        sink.append(chunk)
        if on_line is None:
            continue
        partial += chunk
        *lines, partial = partial.split(b"\n")
        for line in lines:
            on_line(line.decode(errors="replace"))
    if partial and on_line is not None:
        on_line(partial.decode(errors="replace"))


def _feed(pipe: Any, data: bytes) -> None:
    """Write the data to the stdin pipe of a child, then close it. A child that stopped is not an error.
    Raises nothing."""
    try:
        pipe.write(data)
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def run_command(
    deadline: Deadline,
    args: list[str],
    *,
    stdin: bytes | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    on_line: Callable[[str], None] | None = None,
    merge_stderr: bool = False,
) -> Completed:
    """Run a command until it ends. run_command kills the command at the deadline. With on_line, each line of
    stdout and stderr goes to on_line when it arrives. The result also contains the lines.

    The readers wait at most OUTPUT_GRACE seconds for the end of the output after the command ends.

    Returns the Completed result. An already-expired deadline starts no process and returns killed=True
    with duration 0.0. A command that the deadline killed has killed=True. A command that a signal stopped
    has a negative rc. Raises OSError if the program cannot start (for example, it does not exist): each
    caller turns it into its own error. An exception during the wait (for example KeyboardInterrupt) kills
    the command and goes to the caller."""
    if deadline.expired():
        return Completed(-1, b"", b"", 0.0, True)
    start = time.monotonic()
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )  # kill() stops the children of the command too
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    stop = threading.Event()
    threads = [threading.Thread(target=_pump, args=(proc.stdout, out_chunks, on_line, stop), daemon=True)]
    if not merge_stderr:
        threads.append(threading.Thread(target=_pump, args=(proc.stderr, err_chunks, on_line, stop), daemon=True))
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
                if deadline.expired():
                    _kill(proc)
                    killed = True
                    break
    except BaseException:
        # An exception (for example KeyboardInterrupt) stops the wait. The command must also stop.
        _kill(proc)
        stop.set()
        for th in threads:
            th.join(0.5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        raise
    until = time.monotonic() + OUTPUT_GRACE
    for th in threads:
        th.join(max(0.0, until - time.monotonic()))
    stop.set()  # a process outside the group holds a pipe: stop the readers
    for th in threads:
        th.join()
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()
    return Completed(proc.returncode, b"".join(out_chunks), b"".join(err_chunks), time.monotonic() - start, killed)


def timestamp(fraction: bool = True) -> str:
    """Returns the current time as an RFC 3339 UTC time: 2026-12-07T10:00:00.123456Z. With
    fraction=False, the time has whole seconds. Raises nothing."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ" if fraction else "%Y-%m-%dT%H:%M:%SZ")
