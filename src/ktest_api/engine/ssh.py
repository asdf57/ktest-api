"""Commands on nodes with the system OpenSSH client, so the user's ssh config, agent,
certificates and jump hosts all apply."""

import os
import re
import subprocess
import threading
from dataclasses import dataclass

from .._current import KtestError
from .proc import Context, background, run_command
from .site import SSH, Node

# The line that ssh logs for each new host key when the keys are not recorded (UserKnownHostsFile=/dev/null).
_KNOWN_HOSTS_LINE = re.compile(r"^Warning: Permanently added .* to the list of known hosts\.\r?\n", re.MULTILINE)


@dataclass
class Result:
    rc: int
    stdout: str
    stderr: str
    duration: float
    raw_stdout: bytes = b""


def quote(s: str) -> str:
    """s as one single-quoted POSIX shell word."""
    return "'" + s.replace("'", "'\\''") + "'"


class Client:
    """Runs commands with the site's SSH settings. With a control dir, all commands to a node
    share one OpenSSH master connection, so bursts of reads do not hit sshd's MaxStartups."""

    def __init__(self, cfg: SSH) -> None:
        self.cfg = cfg
        self.control_dir = ""
        self._lock = threading.Lock()
        self._node_locks: dict[str, threading.Lock] = {}

    def multiplex(self, directory: str) -> None:
        self.control_dir = directory

    def warm(self, nodes: list[Node]) -> None:
        """Open each node's master connection now, in the background, so first commands do not
        wait for SSH setup. A node that does not answer is reported by its first command."""
        if not self.control_dir:
            return
        for n in nodes:
            threading.Thread(target=self._ensure_master, args=(background(), n), daemon=True).start()

    def run(self, ctx: Context, n: Node, cmd: str, sudo: bool, stdin: str | bytes = "") -> Result:
        """cmd on the node with sh -c, under sudo when become is set and sudo is true. A node with
        the user root needs no sudo."""
        remote = "sh -c " + quote(cmd)
        if sudo and self.cfg.become == "sudo" and n.user != "root":
            remote = "sudo -n " + remote
        self._ensure_master(ctx, n)
        args = ["ssh", *self._args(n), "--", remote]
        data = stdin.encode() if isinstance(stdin, str) else stdin
        done = run_command(ctx, args, stdin=data if data else None)
        stderr = _KNOWN_HOSTS_LINE.sub("", done.stderr.decode(errors="replace"))
        res = Result(done.rc, done.stdout.decode(errors="replace"), stderr, done.duration, done.stdout)
        e = ctx.err()
        if e is not None:
            raise KtestError(f"ssh {n.name}: {e}")
        if done.rc == 255:  # ssh did not reach the node; a remote command exiting 255 is reported the same way
            cause = res.stderr.strip() or "exit 255 and no message from ssh"
            raise KtestError(f"ssh to {n.name} failed: {cause}")
        if done.rc < 0:  # killed by a signal
            res.rc = -1
        return res

    def boot_id(self, ctx: Context, n: Node) -> str:
        res = self.run(ctx, n, "cat /proc/sys/kernel/random/boot_id", False)
        if res.rc != 0:
            raise KtestError(f"reading boot_id on {n.name}: rc={res.rc} {res.stderr.strip()}")
        bid = res.stdout.strip()
        if not bid:
            raise KtestError(f"empty boot_id on {n.name}")
        return bid

    def _args(self, n: Node) -> list[str]:
        strict = "yes" if self.cfg.strict_host_keys else "no"
        args = [
            "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self.cfg.connect_timeout}", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=3", "-o", "StrictHostKeyChecking=" + strict
        ]
        if self.cfg.identity:
            args += ["-i", self.cfg.identity, "-o", "IdentitiesOnly=yes"]
        if self.cfg.certificate:
            args += ["-o", "CertificateFile=" + self.cfg.certificate]
        if self.cfg.known_hosts:
            args += ["-o", "UserKnownHostsFile=" + self.cfg.known_hosts]
        elif not self.cfg.strict_host_keys:
            # No check: do not record the keys either. run() removes the "Permanently added" line.
            # Do not lower LogLevel: ssh logs some causes of a failure at INFO ("Connection closed by").
            args += ["-o", "UserKnownHostsFile=/dev/null"]
        if self.cfg.proxy_jump:
            args += ["-J", self.cfg.proxy_jump]
        if self.control_dir:
            # Use the node's master if it is up; otherwise ssh connects directly.
            args += ["-o", "ControlMaster=no", "-o", "ControlPath=" + self._socket(n)]
        for o in self.cfg.options:
            args += ["-o", o]
        for o in n.options:
            args += ["-o", o]
        if n.port:
            args += ["-p", str(n.port)]
        target = f"{n.user}@{n.address}" if n.user else n.address
        return [*args, target]

    def _socket(self, n: Node) -> str:
        return os.path.join(self.control_dir, n.name + ".sock")

    def _ensure_master(self, ctx: Context, n: Node) -> None:
        """Start the node's shared connection when there is none: no stdio, backgrounded (-f),
        so no command waits on it; it exits when the engine closes (close_masters), after an hour
        unused, or when the node goes away."""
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
            # No pipes: the backgrounded master would hold them open.
            timeout = 20.0
            rem = ctx.remaining()
            if rem is not None:
                timeout = min(timeout, rem)
            try:
                subprocess.run(["ssh", *args],
                               stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,
                               timeout=timeout,
                               check=False)
            except subprocess.TimeoutExpired:
                pass

    def close_masters(self, nodes: list[Node]) -> None:
        if not self.control_dir:
            return
        for n in nodes:
            base = self._args(n)
            subprocess.run(["ssh", *base[:-1], "-O", "exit", base[-1]], capture_output=True, check=False)
