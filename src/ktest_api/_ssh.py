"""Commands on nodes with the OpenSSH client of the system. Thus the ssh config, the agent, the
certificates and the jump hosts of the user apply."""

import concurrent.futures
import logging
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass

from . import _values
from ._inventory import Node
from ._proc import Deadline, run_command
from .errors import CommandFailed, InvalidValue, JSONError, Unreachable, WaitTimeout
from .limits import at_most
from .result import Result as CommandResult
from .result import WaitResult

log = logging.getLogger("ktest_api")

MASTER_START = 20.0  # seconds for the start of one master connection
MASTER_STOP = 0.5  # seconds that close waits for the masters after SIGTERM; then it sends SIGKILL

# The stderr lines that ssh or sudo write also when the command works. They are not output of the command.
# Client.run removes them from the stderr of each Result, and logs each one at DEBUG. Thus a check that each
# stderr line is known (for example "No such file") sees only the lines of the command. The patterns:
# - ssh with UserKnownHostsFile=/dev/null, for each new host key.
# - OpenSSH 10.1 and later, for a key exchange that is not post-quantum: the warning and its two "** " lines.
# - sudo, if the host name of the node is not in /etc/hosts.
NOISE_PATTERNS = (
    r"Warning: Permanently added .* to the list of known hosts\.",
    r"\*\* WARNING: connection is not using a post-quantum key exchange algorithm\.(?:\r?\n\*\* .*){0,2}",
    r"sudo: unable to resolve host .*",
)
_NOISE = re.compile("|".join(rf"^(?:{p})\r?(?:\n|\Z)" for p in NOISE_PATTERNS), re.MULTILINE)

# The start of each remote command. The login shell of the SSH user expands $PATH, and env runs the
# command (or sudo) with the sbin directories at the end of the PATH. A user that is not root often has
# no sbin on its PATH: then ethtool, bridge and devlink are "command not found". env also gives the
# messages of the programs in English (LC_MESSAGES=C), so that a text match ("No such file") works. It
# removes LC_ALL, which ssh can send (SendEnv) and which wins over LC_MESSAGES; LC_CTYPE stays. env comes
# before sudo, so the argv of sudo stays exact for a sudoers rule. sudo finds the program on this PATH, or
# on its secure_path if sudoers sets one.
PATH_PREFIX = 'env -u LC_ALL LC_MESSAGES=C "PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin" '

# The seconds between the end of a command on the node (`timeout`) and the local deadline: the 2 seconds of
# `timeout -k 2`, and time for ssh.
NODE_GRACE = 5.0


@dataclass
class Result:
    """The result of a command on a node. rc is -1 if a signal stopped the ssh client. raw_stdout is
    stdout as bytes."""

    rc: int
    stdout: str
    stderr: str
    duration: float
    raw_stdout: bytes = b""


def remove_noise(node: str, stderr: str) -> str:
    """Remove the lines of NOISE_PATTERNS from the stderr of a command on the node, and log each one at DEBUG.

    Returns:
        The stderr with no noise lines. The other lines stay in their order.

    Raises:
        Nothing."""
    for m in _NOISE.finditer(stderr):
        log.debug("%s: a line of ssh or sudo, not of the command: %s", node, m.group().rstrip())
    return _NOISE.sub("", stderr)


def node_end(deadline: Deadline, max_seconds: float | None, end_on_node: bool) -> float | None:
    """The seconds after which the node ends a command (`timeout`): the time left of the deadline, at most
    max_seconds. It is at least 0.001, because `timeout 0` does not end the command.

    Returns:
        The seconds, or None if the node does not end the command: max_seconds is None and end_on_node is
        false, or there is no deadline and no max_seconds.

    Raises:
        Nothing."""
    if max_seconds is None and not end_on_node:
        return None
    end = at_most(deadline.remaining(), max_seconds)
    return None if end is None else max(end, 0.001)


def quote(s: str) -> str:
    """Returns s as one POSIX shell word in single quotes. Raises nothing."""
    return "'" + s.replace("'", "'\\''") + "'"


class Client:
    """Runs commands on nodes with ssh. identity: a private key file, or "" for the SSH agent and
    ~/.ssh/config. options: ssh -o options of the caller. They come before the defaults of this client,
    so they replace them (ssh uses the first value of an option). Without StrictHostKeyChecking or
    UserKnownHostsFile in options, ssh does not check the host keys and does not record them.

    With a control directory, all commands to a node use one OpenSSH master connection. Thus many reads
    at the same time do not reach the MaxStartups limit of sshd."""

    def __init__(self, identity: str = "", options: list[str] | None = None, max_seconds: float | None = None) -> None:
        """Keep the settings. max_seconds (Limits.max_seconds) caps the deadline of each command. It runs
        nothing. Raises nothing."""
        self.max_seconds = max_seconds
        self.identity = identity
        self.options = list(options or [])
        self.control_dir = ""
        self._lock = threading.Lock()
        self._node_locks: dict[str, threading.Lock] = {}

    def multiplex(self, directory: str) -> None:
        """Send the commands through one master connection for each node, with its socket in `directory`.
        It runs nothing now. Raises nothing."""
        self.control_dir = directory

    def run(
        self,
        deadline: Deadline,
        n: Node,
        cmd: str | list[str],
        sudo: bool,
        stdin: str | bytes = "",
        end_on_node: bool = False,
    ) -> Result:
        """Run cmd on the node, under sudo if sudo is true. A node with the user root needs no sudo.
        A str runs with sh -c. A list is an exact command: the program and its arguments, with no
        shell, so that a sudoers rule can allow exactly that command. PATH_PREFIX comes before each
        command: the PATH has the sbin directories.

        The node also ends the command when max_seconds is set, or when end_on_node is true. Then
        `timeout -k 2 <seconds>` comes before the command, and before `sudo`: thus the argv of sudo stays
        exact. <seconds> is the time left of the deadline, at most max_seconds, with three decimals.
        timeout sends SIGTERM, and sudo sends it on to its command. After 2 more seconds, timeout sends
        SIGKILL. sudo cannot send SIGKILL on: a command under sudo that ignores SIGTERM continues. The local
        deadline is NODE_GRACE seconds after the end on the node, so the node ends the command first.

        Each node command comes here. Thus this is the one cap of Limits.max_seconds for the nodes.

        Returns:
            The Result with the exit code of the command, also when it is not 0. The rc is -1 if a signal
            stopped the ssh client.

        Raises:
            InvalidValue: cmd has a NUL character or a lone surrogate: no program can get it. Nothing runs.
            TypeError: a part of cmd is not a str. Nothing runs.
            Unreachable: SSH does not reach the node, the ssh program cannot start, or the exit code is
                255. ssh gives 255 for its own failure, and a remote command with the exit code 255 looks
                the same.
            WaitTimeout: the deadline ends before the command, and the client kills the command. Also: the
                node ended the command (the exit code is 124, 137 or 255 after the full time)."""
        if isinstance(cmd, str):
            parts = [cmd]
        elif isinstance(cmd, list):
            if not cmd:
                raise InvalidValue(f"{n.name}: the command list is empty")
            parts = cmd
        else:
            raise TypeError(f"{n.name}: the command must be a str or a list of str, not {type(cmd).__name__}")
        for part in parts:
            _values.plain_text(part, f"{n.name}: the command")
        if isinstance(stdin, str):
            _values.no_surrogate(stdin, f"{n.name}: stdin")
        elif not isinstance(stdin, bytes):
            raise TypeError(f"{n.name}: stdin must be a str or bytes, not {type(stdin).__name__}")
        exact = isinstance(cmd, list)
        remote = shlex.join(cmd) if isinstance(cmd, list) else "sh -c " + quote(cmd)
        if sudo and n.user != "root":
            remote = ("sudo -n -- " if exact else "sudo -n ") + remote
        if deadline.expired():
            state = "not sent: the time ran out before the command"
            raise WaitTimeout(f"{n.name}: the end of `{remote[:200]}`", WaitResult(False, 0.0, state))
        end = node_end(deadline, self.max_seconds, end_on_node)
        if end is not None:
            deadline = Deadline(end + NODE_GRACE)
            remote = f"timeout -k 2 {end:.3f} " + remote
        remote = PATH_PREFIX + remote
        self._ensure_master(deadline, n)
        args = ["ssh", *self._args(n), "--", remote]
        data = stdin.encode() if isinstance(stdin, str) else stdin
        try:
            done = run_command(deadline, args, stdin=data if data else None)
        except OSError as e:  # for example: no ssh program
            raise Unreachable(f"ssh {n.name}: {e}") from e
        stderr = remove_noise(n.name, done.stderr.decode(errors="replace"))
        res = Result(done.rc, done.stdout.decode(errors="replace"), stderr, done.duration, done.stdout)
        # timeout exits with 124 after SIGTERM. After SIGKILL, it exits with 137, or SIGKILL also stops
        # timeout itself: then ssh gives 255 (the remote command ended by a signal).
        ended = end is not None and done.rc in (124, 137, 255) and done.duration >= end
        if done.killed or ended:
            state = {"stdout": res.stdout[-500:], "stderr": res.stderr[-500:]}
            raise WaitTimeout(f"{n.name}: the end of `{remote[:200]}`", WaitResult(False, done.duration, state))
        if done.rc == 255:  # ssh did not reach the node. A remote command with exit code 255 gives the same error.
            cause = res.stderr.strip() or "exit 255 and no message from ssh"
            raise Unreachable(f"ssh to {n.name} failed: {cause}")
        if done.rc < 0:  # a signal killed the command
            res.rc = -1
        return res

    def boot_id(self, deadline: Deadline, n: Node) -> str:
        """Returns the boot ID of the node, from /proc/sys/kernel/random/boot_id. Raises CommandFailed if
        cat fails, JSONError if the boot ID is empty, Unreachable if ssh does not reach the node, and
        WaitTimeout if the deadline ends."""
        cmd = ["cat", "/proc/sys/kernel/random/boot_id"]
        res = self.run(deadline, n, cmd, False)
        if res.rc != 0:
            raise CommandFailed(n.name, shlex.join(cmd), CommandResult(res.rc, res.stdout, res.stderr, res.duration))
        bid = res.stdout.strip()
        if not bid:
            raise JSONError(f"{n.name}: {shlex.join(cmd)} gives an empty boot ID")
        return bid

    def _args(self, n: Node) -> list[str]:
        """Returns the ssh arguments for the node: the options, the identity, the control socket, the port
        and, last, the target. Raises nothing."""
        args: list[str] = []
        for o in [*self.options, *n.options]:
            args += ["-o", o]
        args += [
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=5",
            "-o",
            "ServerAliveCountMax=3",
        ]
        keys = {o.split("=", 1)[0].strip().lower() for o in [*self.options, *n.options]}
        if not keys & {"stricthostkeychecking", "userknownhostsfile"}:
            # No check: also do not record the keys. run() removes the "Permanently added" line.
            # Do not lower LogLevel: ssh logs some causes of a failure at INFO ("Connection closed by").
            args += ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
        if self.identity:
            args += ["-i", self.identity, "-o", "IdentitiesOnly=yes"]
        if self.control_dir:
            # Use the master connection of the node if it is up. If not, ssh connects directly.
            args += ["-o", "ControlMaster=no", "-o", "ControlPath=" + self._socket(n)]
        if n.port:
            args += ["-p", str(n.port)]
        target = f"{n.user}@{n.address}" if n.user else n.address
        return [*args, target]

    def _socket(self, n: Node) -> str:
        """Returns the path of the control socket of the node. Raises nothing."""
        return os.path.join(self.control_dir, n.name + ".sock")

    def _ensure_master(self, deadline: Deadline, n: Node) -> None:
        """Start the shared connection of the node if there is none. It has no stdio and runs in the
        background (-f), so no command waits for it. It stops when the client closes (close_masters),
        after one hour without use, or when the node goes away. Raises nothing: if the master does not
        start in time or the ssh program cannot start, the command connects directly, and the command
        reports the failure."""
        if not self.control_dir:
            return
        with self._lock:
            lock = self._node_locks.setdefault(n.name, threading.Lock())
        with lock:
            if os.path.exists(self._socket(n)):
                return
            base = self._args(n)
            target = base[-1]
            args = list(base[:-1])
            for i in range(len(args) - 1):
                if args[i] == "-o" and args[i + 1].startswith("ControlMaster="):
                    args[i + 1] = "ControlMaster=yes"
            args += ["-o", "ControlPersist=1h", "-N", "-f", target]
            # No pipes: the master in the background would keep them open.
            timeout = MASTER_START
            rem = deadline.remaining()
            if rem is not None:
                timeout = min(timeout, rem)
            try:
                subprocess.run(
                    ["ssh", *args],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError):
                pass

    def start_masters(self, nodes: list[Node]) -> None:
        """Start the master connection of each node, all at the same time. Each start has MASTER_START
        seconds. Raises nothing: a node whose master does not start gets a warning on the logger
        "ktest_api", and its first command connects directly and reports the failure."""
        if not self.control_dir or not nodes:
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(nodes))) as pool:
            list(pool.map(lambda n: self._ensure_master(Deadline(MASTER_START), n), nodes))
        for n in nodes:
            if not os.path.exists(self._socket(n)):
                log.warning("%s: the SSH master connection did not start; each command connects directly", n.name)

    def close_masters(self) -> None:
        """Stop each SSH process of this client: the master connections, and also the commands that run now
        through them (they fail). After the call, no new master starts, and a command connects directly.

        It finds the processes by name (ssh) and by the control directory in their command line, so it also
        finds a master that a command started. It sends SIGTERM, and scans again until no process is left
        (a master that starts during the call is found too). MASTER_STOP seconds after the first SIGTERM, it
        sends SIGKILL to each process that is still there. Each process thus gets SIGTERM first, also when a
        scan of /proc is slow. The call takes about MASTER_STOP seconds plus two scans at most.

        Raises:
            Nothing."""
        directory = self.control_dir
        if not directory:
            return
        self.control_dir = ""
        tag = f"ControlPath={directory}/"
        end: float | None = None  # the time for SIGKILL: it starts at the first SIGTERM, not before the scan
        sent: set[int] = set()
        while True:
            pids = ssh_processes_with(tag)
            if not pids:
                return
            if end is not None and time.monotonic() >= end:
                for pid in pids:
                    signal_process(pid, signal.SIGKILL)
                return
            for pid in pids:
                if pid not in sent:
                    signal_process(pid, signal.SIGTERM)
                    sent.add(pid)
            if end is None:
                end = time.monotonic() + MASTER_STOP
            time.sleep(0.02)


def ssh_processes_with(text: str) -> list[int]:
    """Find the local ssh processes (the name of the program is ssh) whose command line has text. It reads
    /proc, so it works on Linux only (Nodes checks this when it starts).

    Returns:
        Their process ids. A process that ends during the scan, and a zombie (it has no command line), are
        not in the list.

    Raises:
        Nothing."""
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/cmdline", "rb") as f:
                argv = f.read().decode(errors="replace").split("\0")
        except OSError:
            continue
        if _is_ssh_match(argv, text):
            found.append(int(name))
    return found


def _is_ssh_match(argv: list[str], text: str) -> bool:
    """Tell if argv is an ssh process matching `text`: either an ssh command with `text` in its arguments,
    or an OpenSSH mux master whose process title is `ssh: <dir>/... [mux]` after setproctitle.

    Returns:
        True if the process matches, else False.

    Raises:
        Nothing."""
    if not argv:
        return False
    if os.path.basename(argv[0]) == "ssh" and any(text in arg for arg in argv):
        return True
    if text.startswith("ControlPath="):
        return argv[0].startswith("ssh: ") and text.removeprefix("ControlPath=") in argv[0]
    return False


def signal_process(pid: int, sig: signal.Signals) -> None:
    """Send sig to the process pid. Raises nothing: a process that is gone is not an error."""
    try:
        os.kill(pid, sig)
    except OSError:
        return
