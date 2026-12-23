"""The container runtime of a node, through crictl: node.cri.

node.cri works with each crictl version from v1.11 to v1.37. The tests used CRI v1alpha2 and CRI v1. Each method
runs `crictl <command> -o json` with no filter flags. The flags differ between versions. Thus the methods filter the
data in Python.

The methods read only the core fields of the CRI messages. Each crictl version prints these fields. A newer field is
None if a version does not print it. With raw=True, each object keeps all the crictl output in `raw`.

Some crictl versions cannot speak to some runtimes. For example, crictl v1.23 speaks only CRI v1alpha2, and
containerd 2 speaks only CRI v1. Then the method raises CommandFailed with the crictl message.

crictl needs root. Thus each method uses sudo.

The times are seconds since the boot of the node, as in node.systemd.unit_timeline(). A negative time is before
the boot.
For example, an exited container of the last boot has a negative time.
"""

import dataclasses
import datetime
import heapq
import json
import re
import shlex
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import _stderr, _values
from ._json import field_dict, field_int, field_list, field_values, loads_dict
from ._util import Duration, raw_data, seconds
from .errors import CommandFailed, InvalidValue, JSONError, NotFound
from .kubernetes import Pod
from .limits import refuse_write
from .result import Items, LogLine, LogText, log_lines, log_since, timed_lines

if TYPE_CHECKING:
    from .node import Node
    from .result import Result

_SANDBOX_STATES = {0: "ready", 1: "notready"}
_CONTAINER_STATES = {0: "created", 1: "running", 2: "exited", 3: "unknown"}


@dataclass(frozen=True)
class RuntimeVersion:
    """The versions of crictl, of the runtime and of the CRI API."""

    crictl: str  # the version of crictl, for example "v1.37.0". "unknown" for a dev build of crictl.
    runtime_name: str  # for example "containerd"
    runtime_version: str
    cri_api_version: str  # "v1alpha2" or "v1"
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Sandbox:
    """A pod as the runtime sees it."""

    id: str
    name: str  # the name of the pod
    namespace: str
    pod_uid: str
    state: str  # "ready" or "notready"
    created: float  # seconds since the boot
    attempt: int  # the number of the sandbox for this pod (0 for the first)
    labels: dict[str, str]
    annotations: dict[str, str]
    runtime_handler: str | None  # None: this crictl version does not show it
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Container:
    """A container as the runtime sees it."""

    id: str
    name: str  # the name of the container in its pod
    sandbox_id: str
    pod_name: str
    pod_namespace: str
    pod_uid: str
    image: str
    image_ref: str
    state: str  # "created", "running", "exited" or "unknown"
    created: float  # seconds since the boot
    attempt: int  # the restart count of this container in its pod
    labels: dict[str, str]
    annotations: dict[str, str]
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Inspect:
    """The output of crictl inspect (a container) or crictl inspectp (a sandbox). The "info" of the
    runtime differs between runtimes: read it from raw."""

    id: str
    state: str  # a container: "created", "running", "exited"; a sandbox: "ready", "notready"
    pid: int | None  # the main process on the node (info.pid), or None if the runtime shows none
    raw: dict[str, Any] | None = field(
        default=None, compare=False, repr=False
    )  # all the output, with the "info" of the runtime


@dataclass(frozen=True)
class ContainerStatus:
    """The status of one container, from crictl inspect. The times are seconds since the boot. None means "not yet"."""

    id: str
    state: str  # "created", "running", "exited" or "unknown"
    exit_code: int  # 0 while the container runs
    reason: str  # for example "Completed", "Error", "OOMKilled"
    message: str
    created: float | None
    started: float | None
    finished: float | None
    raw: dict[str, Any] | None = field(
        default=None, compare=False, repr=False
    )  # all the output of crictl inspect, with the "info" of the runtime


@dataclass(frozen=True)
class Image:
    """An image on the node, as the runtime sees it."""

    id: str
    tags: list[str]
    digests: list[str]
    size: int  # bytes
    pinned: bool | None  # None: this crictl version does not show it
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class ContainerStats:
    """The resource use of one container. A value is None if the runtime does not give it."""

    container_id: str
    cpu_ns: int | None  # the CPU time of the container, in nanoseconds
    memory_bytes: int | None  # the working set
    writable_layer_bytes: int | None
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)


class Cri:
    """The container runtime of the node, through crictl. Use node.cri to get it."""

    def __init__(self, node: "Node") -> None:
        """Keep the node. The constructor runs no command. Raises nothing."""
        self.node = node

    def version(self, raw: bool = False) -> RuntimeVersion:
        """The versions of crictl, of the runtime and of the CRI API. crictl runs under sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The RuntimeVersion. A field that crictl does not print is "".

        Raises:
            CommandFailed: crictl fails, for example when it cannot reach the runtime.
            JSONError: `crictl --version` does not print "crictl version <word>", or `crictl version` does not
                print RuntimeName, RuntimeVersion and RuntimeApiVersion.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        client = self.node.run(["crictl", "--version"], check=True, sudo=True).stdout
        runtime = self.node.run(["crictl", "version"], check=True, sudo=True).stdout
        return parse_version(client + runtime, raw)

    def sandboxes(self, namespace: str | None = None, state: str | None = None, raw: bool = False) -> list[Sandbox]:
        """The pod sandboxes on the node, oldest first. namespace and state ("ready", "notready") select the
        sandboxes. crictl runs under sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The sandboxes. The list is empty if none matches.

        Raises:
            CommandFailed: crictl fails, for example when it cannot reach the runtime, or the command that
                reads the clock of the node fails.
            JSONError: the output of crictl is not JSON or has an item with no ID, or the clock of the
                node gives no time and uptime.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            InvalidValue: namespace or state is "". Nothing runs.
            TypeError: namespace or state is not a str or None, or raw is not a bool. Nothing runs."""
        _values.optional_filter(namespace, "namespace")
        _values.optional_filter(state, "state")
        _values.boolean(raw, "raw")
        boot, out = self._crictl(["pods", "-o", "json"])
        found = parse_sandboxes(out or "", boot, raw)
        return [s for s in found if namespace in (None, s.namespace) and state in (None, s.state)]

    def sandbox(self, pod: Pod, raw: bool = False) -> Sandbox | None:
        """The sandbox of the Kubernetes pod. The method finds the sandbox by pod.runtime_uid. Thus it also
        finds the sandbox of a static pod. crictl runs under sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The ready sandbox. If no sandbox is ready, the newest one. None if the runtime has no sandbox
            for the pod.

        Raises:
            CommandFailed: crictl fails, for example when it cannot reach the runtime, or the command that
                reads the clock of the node fails.
            JSONError: the output of crictl is not JSON or has an item with no ID, or the clock of the
                node gives no time and uptime.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            TypeError: pod is not a Pod, or raw is not a bool. Nothing runs."""
        uid = _values.instance(pod, Pod, "pod").runtime_uid
        _values.boolean(raw, "raw")
        mine = [s for s in self.sandboxes(raw=raw) if s.pod_uid == uid]
        ready = [s for s in mine if s.state == "ready"]
        return (ready or mine)[-1] if mine else None

    def containers(self, pod: Pod | None = None, state: str | None = None, raw: bool = False) -> list[Container]:
        """The containers on the node, oldest first. The list includes the exited containers. pod and state
        ("created", "running", "exited", "unknown") select the containers. crictl runs under sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The containers. The list is empty if none matches.

        Raises:
            CommandFailed: crictl fails, for example when it cannot reach the runtime, or the command that
                reads the clock of the node fails.
            JSONError: the output of crictl is not JSON or has an item with no ID, or the clock of the
                node gives no time and uptime.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            InvalidValue: state is "". Nothing runs.
            TypeError: pod is not a Pod or None, state is not a str or None, or raw is not a bool. Nothing
                runs."""
        uid = None if pod is None else _values.instance(pod, Pod, "pod").runtime_uid
        _values.optional_filter(state, "state")
        _values.boolean(raw, "raw")
        boot, out = self._crictl(["ps", "-a", "-o", "json"])
        found = parse_containers(out or "", boot, raw)
        return [c for c in found if uid in (None, c.pod_uid) and state in (None, c.state)]

    def status(self, container: "Container | str", raw: bool = False) -> ContainerStatus | None:
        """The status of a container: the exit code, the reason and the times. The method runs crictl one time
        for each container. crictl runs under sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The ContainerStatus, or None if the runtime has no container with that ID (crictl reports
            "code = NotFound"). A time that is not set yet is None.

        Raises:
            InvalidValue: the ID has a wrong form. Nothing runs.
            TypeError: the container is not a Container or a str, or raw is not a bool. Nothing runs.
            CommandFailed: crictl fails, for example when it cannot reach the runtime, or the command that
                reads the clock of the node fails.
            JSONError: the output of crictl is not a JSON object or has no status ID, or the clock of the
                node gives no time and uptime.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        cid = _cid(container, "container", (Container,))
        _values.boolean(raw, "raw")
        boot, out = self._crictl(["inspect", "-o", "json", cid], missing_ok=True)
        return parse_status(out, boot, raw) if out is not None else None

    def inspect(self, item: "Container | Sandbox | str", sandbox: bool = False, raw: bool = False) -> Inspect | None:
        """crictl inspect of a container. The method uses crictl inspectp for a Sandbox, or when
        sandbox=True. crictl runs under sudo.
        raw=True: .raw holds what the source sent (all the output, with the "info" of the runtime: the cgroup,
        the mounts, ...). Else .raw is None.

        Returns:
            The Inspect, or None if the runtime has no container or sandbox with that ID (crictl reports
            "code = NotFound"). .pid is None if the runtime shows no process.

        Raises:
            InvalidValue: the ID has a wrong form. Nothing runs.
            TypeError: the item is not a Container, a Sandbox or a str, or sandbox or raw is not a bool.
                Nothing runs.
            CommandFailed: crictl fails, for example when it cannot reach the runtime, or the command that
                reads the clock of the node fails.
            JSONError: the output of crictl is not a JSON object or has no status ID, or the clock of the
                node gives no time and uptime.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        cid = _cid(item, "item")
        _values.boolean(raw, "raw")
        command = "inspectp" if _values.boolean(sandbox, "sandbox") or isinstance(item, Sandbox) else "inspect"
        _, out = self._crictl([command, "-o", "json", cid], missing_ok=True)
        return parse_inspect(out, command == "inspectp", raw) if out is not None else None

    def logs(
        self, container: "Container | str", tail: int | None = None, max_bytes: int | None = None
    ) -> LogText | None:
        """The log of a container. The method also works for an exited container and when the API server is
        down. The text includes the stdout and the stderr of the container, in the order of their times.
        tail gives only the last lines. crictl runs under sudo, with --timestamps: the method puts the
        lines of the two streams in order and removes the times.

        max_bytes: the text has at most this many bytes of the log, from the start of the lines that tail
        selects. It counts only the text of the log, as k8s.logs() does, not the times of crictl. Thus the
        method does not give --limit-bytes to crictl (that limit counts the times): crictl sends the current
        log file, which the kubelet rotates (containerLogMaxSize, 10 MiB by default), and the method cuts the
        text. .truncated is True if the text of the log is longer than max_bytes. .truncated tells only the
        byte cut: tail is a selection of lines, not a cut.

        Returns:
            The LogText (text "" if the container wrote nothing), or None if the runtime has no container
            with that ID (crictl reports "code = NotFound").

        Raises:
            InvalidValue: the ID has a wrong form, or tail or max_bytes is less than 1. Nothing runs.
            TypeError: the container is not a Container or a str, or tail or max_bytes is not an int.
                Nothing runs.
            CommandFailed: crictl fails for another cause.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        cid = _cid(container, "container", (Container,))
        _values.optional_count(tail, "tail")
        _values.optional_count(max_bytes, "max_bytes")
        argv = ["crictl", "logs", "--timestamps"]
        if tail is not None:
            argv += ["--tail", str(tail)]
        argv.append(cid)
        res = self.node.run(argv, check=False, sudo=True)
        if res.rc == 0:
            data = merge_logs(res.stdout, res.stderr).encode()
            if max_bytes is None or len(data) <= max_bytes:
                return LogText(data.decode(), False)
            return LogText(data[:max_bytes].decode(errors="ignore"), True)
        if _stderr.cri_not_found(res.rc, res.stderr):
            return None
        raise CommandFailed(self.node.name, shlex.join(argv), res)

    def log_lines(
        self,
        container: "Container | str",
        since: datetime.datetime | None = None,
        tail: int | None = None,
        max_bytes: int | None = None,
    ) -> "Items[LogLine] | None":
        """The lines of the log of a container, each with its time, in the order of the times. The lines of
        the stdout and the stderr are merged. The method also works for an exited container and when the API
        server is down. crictl runs under sudo, with --timestamps. The answer is buffered: all lines come at
        once.
        since: only the lines from this time on. crictl gets it to the second (rounded down), so the first
        lines can be up to 1 s older. A datetime without a time zone is the local time of this machine.
        tail: only the last lines (after since).
        max_bytes: crictl sends at most this many bytes, from the start of the lines that tail selects, with
        the time of each line (--limit-bytes <max_bytes + 1>). The method skips the line that goes over the limit.
        .truncated of the Items tells only the byte cut: tail is a selection of lines, not a cut.

        Returns:
            The lines as Items (empty if the container wrote nothing), or None if the runtime has no
            container with that ID (crictl reports "code = NotFound").

        Raises:
            InvalidValue: the ID has a wrong form, or tail or max_bytes is less than 1. Nothing runs.
            TypeError: the container is not a Container or a str, tail or max_bytes is not an int, or since
                is not a datetime. Nothing runs.
            CommandFailed: crictl fails for another cause.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        cid = _cid(container, "container", (Container,))
        _values.optional_count(tail, "tail")
        _values.optional_count(max_bytes, "max_bytes")
        if since is not None:
            _values.instance(since, datetime.datetime, "since")
        argv = ["crictl", "logs", "--timestamps"]
        if since is not None:
            argv += ["--since", log_since(since)]
        if tail is not None:
            argv += ["--tail", str(tail)]
        if max_bytes is not None:
            argv += ["--limit-bytes", str(max_bytes + 1)]
        argv.append(cid)
        res = self.node.run(argv, check=False, sudo=True)
        if res.rc == 0:
            lines, truncated = log_lines([res.stdout, res.stderr], max_bytes)
            return Items(lines, truncated)
        if _stderr.cri_not_found(res.rc, res.stderr):
            return None
        raise CommandFailed(self.node.name, shlex.join(argv), res)

    def images(self, raw: bool = False) -> list[Image]:
        """The images on the node. crictl runs under sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The images. The list is empty if the node has none.

        Raises:
            CommandFailed: crictl fails, for example when it cannot reach the runtime.
            JSONError: the output of crictl is not JSON or has an item with no ID.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        return parse_images(self.node.run(["crictl", "images", "-o", "json"], sudo=True).stdout, raw)

    def stats(self, raw: bool = False) -> list[ContainerStats]:
        """The resource use of the running containers. A value is None if the runtime does not give it. For
        example, containerd 2 gives no CPU and memory values for some containers. crictl runs under sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            One ContainerStats for each running container. The list is empty if no container runs. A
            value is None if the runtime does not give it.

        Raises:
            CommandFailed: crictl fails, for example when it cannot reach the runtime.
            JSONError: the output of crictl is not JSON or has an item with no ID.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        return parse_stats(self.node.run(["crictl", "stats", "-o", "json"], sudo=True).stdout, raw)

    def stop(self, container: "Container | str", grace: Duration = 10, ignore_not_found: bool = False) -> None:
        """Stop a container. The runtime sends the stop signal. After the `grace` period, the runtime kills the
        container. The kubelet can start the container again. crictl runs under sudo.
        grace: a duration of whole seconds ("30s", 30), 0 or more: crictl stop --timeout <seconds>. The command
        timeout is at least grace + 30 s (at least 60 s, at most Limits.max_seconds).

        Raises:
            InvalidValue: the ID has a wrong form, or `grace` is not a duration of whole seconds. Nothing runs.
            TypeError: the container is not a Container or a str, `grace` is not a str or a number, or
                ignore_not_found is not a bool. Nothing runs.
            NotFound: the runtime has no container with that ID (containerd 1.x). A newer runtime (for
                example containerd 2) stops a missing ID with success: then the call raises nothing. Use
                remove() to get NotFound. With ignore_not_found=True, the call skips only this case and
                returns None.
            CommandFailed: crictl fails, for example when it cannot reach the runtime.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            Refused: Limits.read_only of the node is True (the first check). Nothing runs."""
        refuse_write(self.node.limits, self.node.name, "cri.stop()")
        cid = _cid(container, "container", (Container,))
        period = _grace(grace)
        _values.boolean(ignore_not_found, "ignore_not_found")
        self._act(["stop", "--timeout", period, cid], ignore_not_found, timeout=max(60, int(period) + 30))

    def remove(self, container: "Container | str", grace: Duration = 10, ignore_not_found: bool = False) -> None:
        """Stop a container, then remove it. The method runs crictl stop, then crictl rm, under sudo. If the
        stop finds no container and ignore_not_found=True, the method does not run crictl rm.
        grace: the grace period of the stop, as in stop().

        Raises:
            InvalidValue: the ID has a wrong form, or `grace` is not a duration of whole seconds. Nothing runs.
            TypeError: the container is not a Container or a str, `grace` is not a str or a number, or
                ignore_not_found is not a bool. Nothing runs.
            NotFound: the runtime has no container with that ID. With ignore_not_found=True, the call skips
                only this case and returns None.
            CommandFailed: crictl fails, for example when it cannot reach the runtime.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            Refused: Limits.read_only of the node is True (the first check). Nothing runs."""
        refuse_write(self.node.limits, self.node.name, "cri.remove()")
        cid = _cid(container, "container", (Container,))
        period = _grace(grace)
        _values.boolean(ignore_not_found, "ignore_not_found")
        if self._act(["stop", "--timeout", period, cid], ignore_not_found, timeout=max(60, int(period) + 30)):
            self._act(["rm", cid], ignore_not_found)

    def stop_sandbox(self, sandbox: "Sandbox | str", ignore_not_found: bool = False) -> None:
        """Stop a pod sandbox and its containers. crictl runs under sudo.

        Raises:
            InvalidValue: the ID has a wrong form. Nothing runs.
            TypeError: the sandbox is not a Sandbox or a str, or ignore_not_found is not a bool. Nothing
                runs.
            NotFound: the runtime has no sandbox with that ID (containerd 1.x). A newer runtime (for
                example containerd 2) stops a missing ID with success: then the call raises nothing. Use
                remove_sandbox() to get NotFound. With ignore_not_found=True, the call skips only this case
                and returns None.
            CommandFailed: crictl fails, for example when it cannot reach the runtime.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            Refused: Limits.read_only of the node is True (the first check). Nothing runs."""
        refuse_write(self.node.limits, self.node.name, "cri.stop_sandbox()")
        sid = _cid(sandbox, "sandbox", (Sandbox,))
        _values.boolean(ignore_not_found, "ignore_not_found")
        self._act(["stopp", sid], ignore_not_found)

    def remove_sandbox(self, sandbox: "Sandbox | str", ignore_not_found: bool = False) -> None:
        """Stop a pod sandbox, then remove it with its containers. The method runs crictl stopp, then crictl
        rmp, under sudo. If the stop finds no sandbox and ignore_not_found=True, the method does not run
        crictl rmp.

        Raises:
            InvalidValue: the ID has a wrong form. Nothing runs.
            TypeError: the sandbox is not a Sandbox or a str, or ignore_not_found is not a bool. Nothing
                runs.
            NotFound: the runtime has no sandbox with that ID. With ignore_not_found=True, the call skips
                only this case and returns None.
            CommandFailed: crictl fails, for example when it cannot reach the runtime.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            Refused: Limits.read_only of the node is True (the first check). Nothing runs."""
        refuse_write(self.node.limits, self.node.name, "cri.remove_sandbox()")
        sid = _cid(sandbox, "sandbox", (Sandbox,))
        _values.boolean(ignore_not_found, "ignore_not_found")
        if self._act(["stopp", sid], ignore_not_found):
            self._act(["rmp", sid], ignore_not_found)

    def exec(
        self, container: "Container | str", argv: list[str], timeout: Duration = 60, check: bool = True
    ) -> "Result":
        """Run argv in a running container, with no shell. crictl runs under sudo. timeout: the time that
        ktest-api waits for the command, as in node.run().

        The method runs crictl exec without --sync. This form gives the same result in each crictl
        version. The --sync form differs between versions:
        - crictl v1.11 to v1.13 exit 0.
        - crictl v1.14 to v1.23 put the stderr into the stdout.
        - From crictl v1.24, the stdout of a failed command is lost.

        Returns:
            The Result: the exit code, the stdout and the stderr of the command. With check=False, a
            command that exits with a code other than 0 also gives the Result.

        Raises:
            InvalidValue: the ID has a wrong form, or `timeout` is not a duration. Nothing runs.
            TypeError: the container is not a Container or a str, argv is not a list of str, `timeout` is not
                a str or a number, or check is not a bool. Nothing runs.
            NotFound: the runtime has no container with that ID (crictl reports "code = NotFound"). Also
                with check=False.
            CommandFailed: crictl cannot run the command (also with check=False), or check=True and the
                exit code is not 0.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            Refused: Limits.read_only of the node is True (the first check). Nothing runs."""
        refuse_write(self.node.limits, self.node.name, "cri.exec()")
        cid = _cid(container, "container", (Container,))
        full = ["crictl", "exec", cid, *_values.texts(argv, "argv")]
        seconds(timeout)
        _values.boolean(check, "check")
        cmd = shlex.join(full)
        res = self.node.run(full, check=False, sudo=True, timeout=timeout)
        if res.rc == 0:
            return res
        code, stderr = exec_status(res.stderr)
        if code is None and _stderr.cri_not_found(res.rc, res.stderr):
            raise NotFound(f"{self.node.name}: crictl exec: no container {cid}")
        if code is None:
            raise CommandFailed(self.node.name, cmd, res)
        res = dataclasses.replace(res, rc=code, stderr=stderr)
        if check:
            raise CommandFailed(self.node.name, cmd, res)
        return res

    def pull(self, image: str) -> str:
        """Pull an image from its registry. crictl runs under sudo.

        Returns:
            The image ID: the last word of the output of crictl.

        Raises:
            InvalidValue: the image starts with "-", or has a NUL or a lone surrogate. Nothing runs.
            TypeError: the image is not a str. Nothing runs.
            CommandFailed: crictl fails, for example when it cannot reach the runtime or the registry.
            JSONError: crictl prints no image ID.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            Refused: Limits.read_only of the node is True (the first check). Nothing runs."""
        refuse_write(self.node.limits, self.node.name, "cri.pull()")
        out = self.node.run(["crictl", "pull", _values.image_ref(image)], check=True, sudo=True).stdout
        if not out.split():
            raise JSONError(f"{self.node.name}: crictl pull {image}: no image ID in the output")
        return out.split()[-1]

    def _crictl(self, args: list[str], missing_ok: bool = False) -> tuple[float, str | None]:
        """Run the exact command crictl <args> under sudo, so that a sudoers rule can allow exactly
        that command. The boot time comes from the clock of the node, read with no sudo: the exact
        commands `date +%s.%N` and `cat /proc/uptime`. The two reads are two commands. Thus the boot
        time can be late by the time between them, usually less than 0.1 s.

        Returns the boot time, in seconds since 1970, and the output. If missing_ok is True and crictl
        reports "code = NotFound", returns (0.0, None). Raises CommandFailed if crictl fails for another
        cause or a clock command fails; JSONError if the clock gives no time or no uptime; Unreachable and
        WaitTimeout from node.run."""
        res = self.node.run(["crictl", *args], check=False, sudo=True)
        if res.rc != 0:
            if missing_ok and _stderr.cri_not_found(res.rc, res.stderr):
                return 0.0, None
            raise CommandFailed(self.node.name, shlex.join(["crictl", *args]), res)
        date = self.node.run(["date", "+%s.%N"]).stdout
        proc = self.node.run(["cat", "/proc/uptime"]).stdout
        try:
            now, uptime = float(date), float(proc.split()[0])
        except (ValueError, IndexError) as e:
            raise JSONError(f"{self.node.name}: the time and the uptime: {date!r} {proc!r}") from e
        return now - uptime, res.stdout

    def _act(self, args: list[str], ignore_not_found: bool, timeout: Duration = 60) -> bool:
        """Run the exact command crictl <args> under sudo, for an action on an ID.

        Returns True if the ID exists, False if it does not exist and ignore_not_found is True.
        Raises NotFound if the ID does not exist (not with ignore_not_found=True), CommandFailed for another
        failure of crictl, and Unreachable or WaitTimeout from node.run."""
        res = self.node.run(["crictl", *args], check=False, sudo=True, timeout=timeout)
        if res.ok:
            return True
        if _stderr.cri_not_found(res.rc, res.stderr):
            if ignore_not_found:
                return False
            raise NotFound(f"{self.node.name}: crictl {args[0]}: no ID {args[-1]}: {res.stderr.strip()[:300]}")
        raise CommandFailed(self.node.name, shlex.join(["crictl", *args]), res)


def merge_logs(stdout: str, stderr: str) -> str:
    """Put the lines of `crictl logs --timestamps` in the order of their times, and remove the times. crictl
    writes the stdout of the container to its stdout, and the stderr to its stderr. A line with no time
    (for example a warning of crictl) keeps its place after the line before it in the same stream.

    Returns:
        The lines of the two streams, without the times.

    Raises:
        Nothing."""
    return "".join(text for _, text in heapq.merge(timed_lines(stdout), timed_lines(stderr), key=lambda line: line[0]))


_CRICTL_VERSION = re.compile(r"v?[0-9]+(\.[0-9]+)*")  # a release of crictl: "1.11.0" or "v1.37.0"
_VERSION_FIELDS = ("RuntimeName", "RuntimeVersion", "RuntimeApiVersion")  # each crictl version prints them


def parse_version(out: str, raw: bool = False) -> RuntimeVersion:
    """Read the output of `crictl --version` ("crictl version 1.11.0"), then the output of `crictl version`.
    A dev build of crictl prints "crictl version unknown".
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The RuntimeVersion. The version of a crictl release starts with "v". Another word, for example
        "unknown", stays as crictl prints it.

    Raises:
        JSONError: the first line is not "crictl version <word>", or the output has no RuntimeName,
            RuntimeVersion or RuntimeApiVersion.
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    lines = out.splitlines()
    first = lines[0].split() if lines else []
    if len(first) != 3 or first[:2] != ["crictl", "version"]:
        raise JSONError(f"crictl --version: not 'crictl version <word>': {out[:200]!r}")
    fields = dict(line.split(":", 1) for line in lines[1:] if ":" in line)
    fields = {k.strip(): v.strip() for k, v in fields.items()}
    missing = [k for k in _VERSION_FIELDS if not fields.get(k)]
    if missing:
        raise JSONError(f"crictl version: the output has no {', '.join(missing)}: {out[:200]!r}")
    crictl = first[2]
    if _CRICTL_VERSION.fullmatch(crictl) and not crictl.startswith("v"):
        crictl = "v" + crictl
    return RuntimeVersion(
        crictl=crictl,
        runtime_name=fields["RuntimeName"],
        runtime_version=fields["RuntimeVersion"],
        cri_api_version=fields["RuntimeApiVersion"],
        raw=raw_data(raw, {"crictl --version": lines[0], **fields}),
    )


def parse_sandboxes(out: str, boot: float, raw: bool = False) -> list[Sandbox]:
    """Read the output of `crictl pods -o json`. boot is the boot time of the node, in seconds since 1970.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The sandboxes, oldest first. The list is empty if the list "items" of the output is empty.

    Raises:
        JSONError: the output has a wrong form: it is not a JSON object, or it has no list "items", or an
            item has no id, a state that is not a sandbox state, or a field of a wrong type.
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    what = "crictl pods"
    found = []
    for item in _items(out, "items", what):
        found.append(
            Sandbox(
                id=_id(item, what),
                name=_str(item, what, "metadata", "name"),
                namespace=_str(item, what, "metadata", "namespace"),
                pod_uid=_str(item, what, "metadata", "uid"),
                state=_state(item.get("state"), "SANDBOX_", _SANDBOX_STATES, what),
                created=_since(item.get("createdAt"), boot, what),
                attempt=field_int(field_dict(item, what, "metadata").get("attempt"), what, "metadata.attempt"),
                labels=_strings(item, what, "labels"),
                annotations=_strings(item, what, "annotations"),
                runtime_handler=_optional_str(item, what, "runtimeHandler"),
                raw=raw_data(raw, item),
            )
        )
    return sorted(found, key=lambda s: s.created)


def parse_containers(out: str, boot: float, raw: bool = False) -> list[Container]:
    """Read the output of `crictl ps -a -o json`. boot is the boot time of the node, in seconds since 1970.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The containers, oldest first. The list is empty if the list "containers" of the output is empty.

    Raises:
        JSONError: the output has a wrong form: it is not a JSON object, or it has no list "containers",
            or an item has no id, a state that is not a container state, or a field of a wrong type.
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    what = "crictl ps"
    found = []
    for item in _items(out, "containers", what):
        labels = _strings(item, what, "labels")
        found.append(
            Container(
                id=_id(item, what),
                name=_str(item, what, "metadata", "name"),
                sandbox_id=_str(item, what, "podSandboxId"),
                pod_name=labels.get("io.kubernetes.pod.name", ""),
                pod_namespace=labels.get("io.kubernetes.pod.namespace", ""),
                pod_uid=labels.get("io.kubernetes.pod.uid", ""),
                image=_str(item, what, "image", "image"),
                image_ref=_str(item, what, "imageRef"),
                state=_state(item.get("state"), "CONTAINER_", _CONTAINER_STATES, what),
                created=_since(item.get("createdAt"), boot, what),
                attempt=field_int(field_dict(item, what, "metadata").get("attempt"), what, "metadata.attempt"),
                labels=labels,
                annotations=_strings(item, what, "annotations"),
                raw=raw_data(raw, item),
            )
        )
    return sorted(found, key=lambda c: c.created)


def parse_inspect(out: str, sandbox: bool, raw: bool = False) -> Inspect:
    """Read the output of `crictl inspect -o json <id>`, or of inspectp for a sandbox.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The Inspect. .pid is None if info has no pid, or the pid is 0 (no process).

    Raises:
        JSONError: the output is not a JSON object, the status has no id or a state of a wrong form, or
            info.pid is not a whole number.
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    what = "crictl inspectp" if sandbox else "crictl inspect"
    data = loads_dict(out, what)
    st = field_dict(data, what, "status")
    pid = field_dict(data, what, "info").get("pid")
    if pid is not None and (not isinstance(pid, int) or isinstance(pid, bool)):
        raise JSONError(f"{what}: info.pid is not a whole number: {str(pid)[:100]!r}")
    if sandbox:
        state = _state(st.get("state"), "SANDBOX_", _SANDBOX_STATES, what)
    else:
        state = _state(st.get("state"), "CONTAINER_", _CONTAINER_STATES, what)
    return Inspect(
        id=_id(st, what),
        state=state,
        pid=pid if pid is not None and pid > 0 else None,
        raw=raw_data(raw, data),
    )


def parse_status(out: str, boot: float, raw: bool = False) -> ContainerStatus:
    """Read the output of `crictl inspect -o json <id>`. boot is the boot time of the node, in seconds since 1970.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The ContainerStatus. A time that is not set is None.

    Raises:
        JSONError: the output is not a JSON object, or the status has no id, a state of a wrong form, or a
            field of a wrong type (for example a time that is not a time).
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    what = "crictl inspect"
    data = loads_dict(out, what)
    st = field_dict(data, what, "status")
    return ContainerStatus(
        id=_id(st, what),
        state=_state(st.get("state"), "CONTAINER_", _CONTAINER_STATES, what),
        exit_code=field_int(st.get("exitCode"), what, "status.exitCode"),
        reason=_str(st, what, "reason"),
        message=_str(st, what, "message"),
        created=_since_or_none(st.get("createdAt"), boot, what),
        started=_since_or_none(st.get("startedAt"), boot, what),
        finished=_since_or_none(st.get("finishedAt"), boot, what),
        raw=raw_data(raw, data),
    )


def parse_images(out: str, raw: bool = False) -> list[Image]:
    """Read the output of `crictl images -o json`.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The images. The list is empty if the list "images" of the output is empty.

    Raises:
        JSONError: the output has a wrong form: it is not a JSON object, or it has no list "images", or an
            item has no id or a field of a wrong type.
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    what = "crictl images"
    return [
        Image(
            id=_id(item, what),
            tags=[str(t) for t in field_values(item, what, "repoTags")],
            digests=[str(d) for d in field_values(item, what, "repoDigests")],
            size=field_int(item.get("size"), what, "size"),
            pinned=_optional_bool(item, what, "pinned"),
            raw=raw_data(raw, item),
        )
        for item in _items(out, "images", what)
    ]


def parse_stats(out: str, raw: bool = False) -> list[ContainerStats]:
    """Read the output of `crictl stats -o json`.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        One ContainerStats for each item. The list is empty if the list "stats" of the output is empty.

    Raises:
        JSONError: the output has a wrong form: it is not a JSON object, or it has no list "stats", or an
            item has no attributes.id or a value that is not a whole number.
        TypeError: raw is not a bool."""
    _values.boolean(raw, "raw")
    what = "crictl stats"
    return [
        ContainerStats(
            container_id=_id(field_dict(item, what, "attributes"), what),
            cpu_ns=_value(item, what, "cpu", "usageCoreNanoSeconds"),
            memory_bytes=_value(item, what, "memory", "workingSetBytes"),
            writable_layer_bytes=_value(item, what, "writableLayer", "usedBytes"),
            raw=raw_data(raw, item),
        )
        for item in _items(out, "stats", what)
    ]


_EXEC_EXIT = re.compile(r"command terminated with exit code (\d+)")


def exec_status(stderr: str) -> tuple[int | None, str]:
    """Read the stderr of a failed `crictl exec` without --sync. crictl writes its message on the last
    line. Each version from v1.11 does this.

    Returns:
        The exit code of the command and the stderr of the command. The exit code is None if crictl
        itself failed, for example when the container does not exist: then the stderr is all the input.

    Raises:
        Nothing."""
    lines = stderr.rstrip("\n").split("\n")
    match = _EXEC_EXIT.search(lines[-1])
    if match is None:
        return None, stderr
    rest = "\n".join(lines[:-1])
    return int(match.group(1)), rest + "\n" if rest else ""


def _grace(value: Duration) -> str:
    """Returns a grace period of the caller as whole seconds, for crictl stop --timeout. Raises InvalidValue if
    the value is not a duration of whole seconds, and TypeError if it is not a str or a number."""
    found = seconds(value)
    if not found.is_integer():
        raise InvalidValue(f"grace {value!r}: give whole seconds, for example 10 or '30s'")
    return str(int(found))


def _optional_bool(item: dict[str, Any], what: str, key: str) -> bool | None:
    """Returns the bool at key of an item, or None if this crictl version does not print it. Raises JSONError
    if the value is not a bool."""
    value = item.get(key)
    if value is not None and not isinstance(value, bool):
        raise JSONError(f"{what}: {key} is not a bool: {str(value)[:100]!r}")
    return value


def _cid(
    item: "Container | Sandbox | str",
    what: str,
    allowed: tuple[type[Container] | type[Sandbox], ...] = (Container, Sandbox),
) -> str:
    """Returns the ID of a container or a sandbox, or the str as it is. `what` names the value in the
    message. Raises InvalidValue if the ID has a wrong form, for example a leading "-" (crictl takes it as
    an option). Raises TypeError if the value is not in `allowed` or a str."""
    if isinstance(item, allowed):
        return _values.runtime_id(item.id)
    if not isinstance(item, str):
        names = ", ".join(f"a {cls.__name__}" for cls in allowed)
        raise TypeError(f"{what} must be {names} or a str, not {type(item).__name__}")
    return _values.runtime_id(item)


def _since_or_none(value: Any, boot: float, what: str) -> float | None:
    """Change a CRI time to seconds since the boot. Returns None if the time is not set. Raises JSONError if
    the time has a wrong form."""
    epoch = _epoch(value, what)
    return round(epoch - boot, 3) if epoch is not None else None


def _value(item: dict[str, Any], what: str, *path: str) -> int | None:
    """Read a UInt64Value of the CRI stats, for example {"cpu": {"usageCoreNanoSeconds": {"value": "123"}}}.
    Returns None if the runtime does not give it. Raises JSONError if a part of the path is not an object, or
    the value is not a whole number."""
    inner = field_dict(item, what, *path)
    return field_int(inner["value"], what, ".".join(path)) if "value" in inner else None


def _items(out: str, key: str, what: str) -> list[dict[str, Any]]:
    """Returns the objects of the list `key` in the JSON output. crictl prints each field, also an empty list
    ("items": []). Thus a missing list is a wrong form. Raises JSONError if the output is not a JSON object,
    has no list `key`, or an item is not an object."""
    data = loads_dict(out, what)
    if key not in data:
        raise JSONError(f"{what}: the output has no {key}: {out[:200]!r}")
    return field_list(data, what, key)


def _id(raw: dict[str, Any], what: str) -> str:
    """Returns the id of an item. Raises JSONError if the id is missing, empty or not a str."""
    value = _str(raw, what, "id")
    if not value:
        raise JSONError(f"{what}: an item has no id: {json.dumps(raw)[:300]}")
    return value


def _str(raw: dict[str, Any], what: str, *path: str) -> str:
    """Returns the str at the path of keys, or "" if a part is missing or null. Raises JSONError if a part of
    the path is not an object, or the value is not a str."""
    value = field_dict(raw, what, *path[:-1]).get(path[-1])
    if value is not None and not isinstance(value, str):
        raise JSONError(f"{what}: {'.'.join(path)} is not a str: {str(value)[:100]!r}")
    return value or ""


def _optional_str(raw: dict[str, Any], what: str, key: str) -> str | None:
    """Returns the str at key, or None if this crictl version does not print it. Raises JSONError if the value
    is not a str."""
    value = raw.get(key)
    return None if value is None else _str(raw, what, key)


def _state(value: Any, prefix: str, numbers: dict[int, str], what: str) -> str:
    """Change a CRI state to a short name. "CONTAINER_RUNNING", "RUNNING" and 1 all give "running". Returns
    the name. Raises JSONError if the value is not a state of `numbers`: a missing state, an unknown number
    or an unknown name."""
    if isinstance(value, int) and not isinstance(value, bool) and value in numbers:
        return numbers[value]
    name = str(value).removeprefix(prefix).lower() if isinstance(value, str) else ""
    if name in numbers.values():
        return name
    raise JSONError(f"{what}: {str(value)[:100]!r} is not a state of {prefix.lower()[:-1]}")


def _epoch(value: Any, what: str) -> float | None:
    """Change a CRI time to seconds since 1970.

    The lists give nanoseconds since 1970, as a string or a number. inspect gives RFC 3339 text. Returns None if the
    time is not set: missing, 0, 1970-01-01 or 0001-01-01. Raises JSONError if the time has a wrong form."""
    if isinstance(value, str) and value and not value.isdigit():
        try:
            epoch = datetime.datetime.fromisoformat(value).timestamp()
        except ValueError as e:
            raise JSONError(f"{what}: not a time: {value[:100]!r}") from e
    else:
        epoch = field_int(value, what, "a time") / 1e9
    return epoch if epoch > 0 else None


def _since(value: Any, boot: float, what: str) -> float:
    """Change a CRI time to seconds since the boot. Returns the seconds. A time that is not set gives
    -boot. Raises JSONError if the time has a wrong form."""
    return round((_epoch(value, what) or 0.0) - boot, 3)


def _strings(raw: dict[str, Any], what: str, key: str) -> dict[str, str]:
    """Returns the object at key as a dict of strings, or {} if it is missing or null. Raises JSONError if it
    is not an object."""
    return {str(k): str(v) for k, v in field_dict(raw, what, key).items()}
