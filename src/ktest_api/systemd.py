"""systemd on a node (node.systemd): the boot milestones, the start of each unit, and the restart of a unit."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import _values
from ._stderr import NO_UNIT, path_not_there, says
from ._util import raw_data
from .errors import CommandFailed, InvalidValue, JSONError, NotFound, Refused
from .limits import refuse_write

if TYPE_CHECKING:
    from .node import Node


RESTART_SECONDS = 300  # systemd gives a stop and a start 90 s each by default; the restart job waits for both
COMM_MAX = 15  # the kernel keeps at most 15 characters of a process name (comm); pgrep -x matches it


@dataclass(frozen=True)
class Unit:
    """The state of a systemd unit, and its milestones in seconds since the boot (None: never)."""

    name: str
    load_state: str  # "loaded", "masked", "error", ...
    active_state: str  # "active", "inactive", "failed", "activating", ...
    sub_state: str  # the state of the unit type, for example "running" or "exited"
    result: str  # the result of the last run: "success", "exit-code", "timeout", ...
    restarts: int  # NRestarts: the automatic restarts of the unit
    activating: float | None  # the start of the activation
    main_started: float | None  # the start of the main process
    active: float | None  # the entry to the active state
    deactivating: float | None  # the start of the stop
    inactive: float | None  # the entry to the inactive state
    main_pid: int | None  # the main process; None: no main process now
    exec_main_code: int  # how the last main process ended: 0 not yet, 1 exited, 2 killed, 3 dumped (CLD_*)
    exec_main_status: int  # its exit code, or its signal number
    fragment_path: str  # the unit file; "" if the unit has none
    raw: dict[str, str] | None = field(
        default=None, compare=False, repr=False
    )  # the properties of systemctl show: only with raw=True


@dataclass(frozen=True)
class BootTimeline:
    """The milestones of the current boot of the node, all in seconds since the boot."""

    boot_id: str
    uptime: float  # the seconds since the boot when the call read /proc/uptime
    userspace: float | None  # the start of userspace; None if systemd does not tell it
    boot_finished: float | None  # the end of the boot; None if the boot is not finished
    units: dict[str, Unit | None]  # by the name that systemd gives (kubelet.service); None: no such unit
    failed: list[str]  # the names of the failed units
    files: dict[str, float | None]  # the mtime of each file; None: no such file
    processes: dict[str, float | None]  # the start of the oldest process of each name; None: no process

    def since(self, start: float | None, end: float | None) -> float | None:
        """The time from `start` to `end`, in seconds.

        Returns:
            end - start, or None if one of them is None.

        Raises:
            TypeError: start or end is not a number or None.
            InvalidValue: start or end is NaN."""
        for value, what in ((start, "start"), (end, "end")):
            if value is not None:
                _values.real_number(value, what)
        if start is None or end is None:
            return None
        return end - start


def _props(text: str) -> dict[str, str]:
    """Returns the Key=value lines of systemctl show as a dict. It skips the lines with no "=". Raises
    nothing."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value
    return out


# The properties that Unit reads. Environment is not among them: it can hold a secret.
_UNIT_PROPS = (
    "Id,LoadState,ActiveState,SubState,Result,NRestarts,InactiveExitTimestampMonotonic,"
    "ExecMainStartTimestampMonotonic,ActiveEnterTimestampMonotonic,ActiveExitTimestampMonotonic,"
    "InactiveEnterTimestampMonotonic,MainPID,ExecMainCode,ExecMainStatus,FragmentPath"
)


def _units(out: str, raw: bool) -> dict[str, Unit | None]:
    """Returns the units in the output of `systemctl show -p _UNIT_PROPS`, by their Id. A unit that is not
    found has None. raw=True: .raw holds the properties. Else .raw is None. Raises JSONError for a block with
    no Id, and for a number of a wrong form."""
    found: dict[str, Unit | None] = {}
    for block in out.split("\n\n"):
        if not block.strip():
            continue
        p = _props(block)
        name = p.get("Id")
        if not name:
            raise JSONError(f"systemctl show: a block with no Id: {block[:100]!r}")
        if p.get("LoadState") == "not-found":
            found[name] = None
            continue
        try:
            found[name] = _unit(name, p, raw)
        except ValueError as e:
            raise JSONError(f"systemctl show {name}: a number of a wrong form: {e}") from e
    return found


def _unit(name: str, p: dict[str, str], raw: bool) -> Unit:
    """Returns the Unit of the properties p. Raises ValueError for a number of a wrong form: _units turns
    it into JSONError."""
    return Unit(
        name=name,
        load_state=p.get("LoadState", ""),
        active_state=p.get("ActiveState", ""),
        sub_state=p.get("SubState", ""),
        result=p.get("Result", ""),
        restarts=int(p.get("NRestarts") or 0),
        activating=_usec(p.get("InactiveExitTimestampMonotonic")),
        main_started=_usec(p.get("ExecMainStartTimestampMonotonic")),
        active=_usec(p.get("ActiveEnterTimestampMonotonic")),
        deactivating=_usec(p.get("ActiveExitTimestampMonotonic")),
        inactive=_usec(p.get("InactiveEnterTimestampMonotonic")),
        main_pid=int(p.get("MainPID") or 0) or None,
        exec_main_code=int(p.get("ExecMainCode") or 0),
        exec_main_status=int(p.get("ExecMainStatus") or 0),
        fragment_path=p.get("FragmentPath", ""),
        raw=raw_data(raw, p),
    )


def _props_args(raw: bool) -> list[str]:
    """Returns the arguments of systemctl show: none (all properties) with raw, else -p with the ones that
    Unit reads. Raises nothing."""
    return [] if raw else ["-p", _UNIT_PROPS]


def _first(*values: float | None) -> float:
    """Returns the first value that is not None, or 0.0 if all are None. Raises nothing."""
    return next((v for v in values if v is not None), 0.0)


def _usec(value: str | None) -> float | None:
    """Returns microseconds as seconds, or None for None, "" or "0" (never). Raises ValueError if the
    value is not an integer."""
    if not value or value == "0":
        return None
    return round(int(value) / 1e6, 3)


class Systemd:
    """systemd on a node (node.systemd): the boot milestones, the start of each unit, and the restart of a unit."""

    def __init__(self, node: Node) -> None:
        """Keep the node. It runs nothing. Raises nothing."""
        self._node = node

    def boot_timeline(
        self,
        units: list[str] | None = None,
        files: list[str] | None = None,
        processes: list[str] | None = None,
        sudo: bool = False,
        raw: bool = False,
    ) -> BootTimeline:
        """The boot milestones: from systemd (the start of a unit, the active state, the failed units), the
        time when a file appeared (mtime), and the start of the oldest process for each name. A process name
        is the kernel comm, as `pgrep -x` matches it: at most 15 characters. systemctl, pgrep and the
        reads of /proc run as the SSH user. stat of each file in `files` runs as the SSH user,
        or under sudo with sudo=True: use it for a file in a directory that only root can read.
        The Limits of the node apply to `files`, as in node.file(): with allowed_file_paths, each path and its
        real path (`realpath -e`) must match a pattern, and stat reads the real path.
        raw=True: systemctl sends all properties, also Environment, which can hold a secret. .raw of each
        unit holds them. Else .raw is None.

        Returns:
            The BootTimeline. A unit, a file or a process that is not there has None. A unit has the name
            that systemd gives it: "kubelet" gives the key "kubelet.service". userspace and boot_finished
            are None if systemd does not tell them (boot_finished: the boot is not finished).

        Raises:
            InvalidValue: a unit name has a wrong form, a file is not an absolute path, or a process name is
                longer than 15 characters. Nothing runs.
            TypeError: raw or sudo is not a bool, or units, files or processes is not a list of str. Nothing runs.
            Refused: the limits refuse a file (nothing runs) or its real path.
            CommandFailed: systemctl, stat, pgrep or the read of /proc fails, for example "Permission
                denied" for stat (use sudo=True). A file that does not exist and a process that is not there
                are not failures.
            JSONError: a value of systemctl or /proc has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        _values.boolean(raw, "raw")
        _values.boolean(sudo, "sudo")
        names = [_values.unit_name(u) for u in _values.texts(units, "units")] if units is not None else []
        files = [_values.absolute_path(f, "a file") for f in _values.texts(files, "files")] if files is not None else []
        processes = _values.texts(processes, "processes") if processes is not None else []
        for name in processes:
            if not _values.plain_text(name, "process name"):
                raise InvalidValue("process name is empty: give a process name")
            if len(name) > COMM_MAX:
                raise InvalidValue(f"process name {name!r}: the kernel comm has at most {COMM_MAX} characters")
        for f in files:
            why = self._node.limits.path_refusal(f, "allowed_file_paths")
            if why:
                raise Refused(f"{self._node.name}: boot_timeline(files): {f}: {why}")
        head = self._node.run(
            ["cat", "/proc/sys/kernel/random/boot_id", "/proc/uptime", "/proc/stat"], check=True
        ).stdout.splitlines()
        btimes = [line.split()[1:2] for line in head if line.startswith("btime ")]
        try:
            boot_id, uptime, btime = head[0], float(head[1].split()[0]), int(btimes[0][0])
        except (IndexError, ValueError) as e:
            raise JSONError(f"{self._node.name}: the boot ID, the uptime and btime: {head[:2]} {btimes}") from e
        manager = _props(
            self._node.run(
                ["systemctl", "show", "-p", "UserspaceTimestampMonotonic", "-p", "FinishTimestampMonotonic"],
                check=True,
            ).stdout
        )
        try:
            userspace = _usec(manager.get("UserspaceTimestampMonotonic"))
            boot_finished = _usec(manager.get("FinishTimestampMonotonic"))
        except ValueError as e:
            raise JSONError(f"{self._node.name}: systemctl show: a timestamp of a wrong form: {e}") from e
        unit_map: dict[str, Unit | None] = {}
        if names:
            out = self._node.run(["systemctl", "show", *_props_args(raw), "--", *names], check=True).stdout
            unit_map = _units(out, raw)
        failed = self._node.run(
            ["systemctl", "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager"]
        ).stdout
        failed_list = [line.split()[0] for line in failed.splitlines() if line.strip()]
        file_times = {f: self._file_time(f, btime, sudo) for f in files}
        proc_times = {name: self._process_start(name) for name in processes}
        return BootTimeline(
            boot_id=boot_id,
            uptime=uptime,
            userspace=userspace,
            boot_finished=boot_finished,
            units=unit_map,
            failed=failed_list,
            files=file_times,
            processes=proc_times,
        )

    def _file_time(self, path: str, btime: int, sudo: bool) -> float | None:
        """Returns the mtime of the file in seconds since the boot (btime), or None if stat (or realpath)
        reports "No such file" or "Not a directory". With allowed_file_paths, node.real_path() checks the path
        and its real path first, and stat reads the real path. Raises Refused if the limits refuse the path,
        CommandFailed if stat or realpath fails for another cause, JSONError if the mtime is not a number, and
        Unreachable or WaitTimeout from the command."""
        if self._node.limits.path_patterns("allowed_file_paths") is not None:
            real = self._node.real_path(path, sudo=sudo)
            if real is None:
                return None
            path = real
        res = self._node.run(["stat", "-c", "%Y", "--", path], check=False, sudo=sudo)
        if not res.ok and path_not_there(res.rc, res.stderr):
            return None
        if not res.ok:
            raise CommandFailed(self._node.name, f"stat -c %Y -- {path}", res)
        try:
            return float(int(res.stdout) - btime)
        except ValueError as e:
            raise JSONError(f"{self._node.name}: stat -c %Y {path}: not a number: {res.stdout!r}") from e

    def _process_start(self, name: str) -> float | None:
        """Returns the start of the oldest process with the exact name, in seconds since the boot, or None if
        pgrep finds none (exit code 1 with no stderr) or the process ends before cat reads its stat file.
        Raises CommandFailed if pgrep or cat fails, JSONError if the pid or the start is not a number, and
        Unreachable or WaitTimeout from the command."""
        found = self._node.run(["pgrep", "-xo", "--", name], check=False)
        if found.rc == 1 and not found.stderr.strip():
            return None  # pgrep finds no process
        if not found.ok:
            raise CommandFailed(self._node.name, shlex.join(["pgrep", "-xo", "--", name]), found)
        if not found.stdout.strip().isdigit():
            raise JSONError(f"{self._node.name}: pgrep -xo {name}: not a pid: {found.stdout!r}")
        path = f"/proc/{found.stdout.strip()}/stat"
        res = self._node.run(["cat", "--", path], check=False)
        if not res.ok and path_not_there(res.rc, res.stderr):
            return None  # the process ended
        if not res.ok:
            raise CommandFailed(self._node.name, f"cat -- {path}", res)
        # The second field is the name in parentheses, and the name can have spaces. The start time is the
        # 22nd field: the 20th after the name.
        fields = res.stdout.rpartition(")")[2].split()
        try:
            return int(fields[19]) / 100  # from clock ticks (USER_HZ 100) to seconds
        except (IndexError, ValueError) as e:
            raise JSONError(f"{self._node.name}: {path} of {name}: {res.stdout!r}") from e

    def unit(self, name: str, raw: bool = False) -> Unit | None:
        """The state of one systemd unit now: the load state, the active state, the result, the restarts, the
        main process and its exit, the unit file, and the times of the last start and stop (seconds since the
        boot). It runs the exact command `systemctl show -p <the properties of Unit> -- <name>` as the SSH
        user. The properties are a fixed list: Environment is never among them, because it can hold a secret.
        "kubelet" gives the unit "kubelet.service".
        raw=True: .raw holds the properties of the fixed list. Else .raw is None.

        Returns:
            The Unit, or None if systemd has no such unit (LoadState=not-found).

        Raises:
            InvalidValue: the name is not a unit name, or it is a glob. Nothing runs.
            TypeError: raw is not a bool, or the name is not a str. Nothing runs.
            CommandFailed: systemctl fails.
            JSONError: systemctl gives no Id, or a number of a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        _values.boolean(raw, "raw")
        _values.exact_unit_name(name)
        out = self._node.run(["systemctl", "show", "-p", _UNIT_PROPS, "--", name]).stdout
        found = _units(out, raw)
        if len(found) != 1:
            raise JSONError(f"{self._node.name}: systemctl show {name}: not one unit: {out[:200]!r}")
        return next(iter(found.values()))

    def restart(self, name: str) -> None:
        """Restart one systemd unit. It needs root: it runs the exact command `systemctl restart -- <name>`
        under sudo. systemctl waits for the restart job of systemd: the stop and the start of the unit. It does
        not wait for more, for example for the kubelet to be Ready. A caller that needs more waits with
        `wait.until()`, `wait.node_ready()` or `unit()`. "kubelet" gives the unit "kubelet.service".

        Returns:
            None, when the restart job is done.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: the name is not a unit name, or it is a glob. Nothing runs.
            TypeError: the name is not a str. Nothing runs.
            NotFound: systemd has no such unit ("Unit ... not found").
            CommandFailed: systemctl fails for another cause, for example the unit does not start again
                ("Job for ... failed").
            Unreachable: SSH does not reach the node.
            WaitTimeout: systemctl does not end in RESTART_SECONDS (300 s, at most Limits.max_seconds)."""
        refuse_write(self._node.limits, self._node.name, "systemd.restart()")
        _values.exact_unit_name(name)
        cmd = ["systemctl", "restart", "--", name]
        res = self._node.run(cmd, sudo=True, timeout=RESTART_SECONDS, check=False)
        if not res.ok and says(res.rc, res.stderr, NO_UNIT):
            raise NotFound(f"{self._node.name}: no systemd unit {name}: {res.stderr.strip()}")
        if not res.ok:
            raise CommandFailed(self._node.name, shlex.join(cmd), res)

    def unit_timeline(self, raw: bool = False) -> list[Unit]:
        """Every unit that started in the current boot, from the start of the boot to now, in the order of the
        start of its activation. These are the units of `systemd-analyze plot`, also the units that started
        after the boot finished (the plot stops there). Also the units that ran and stopped. The times are
        seconds since the boot. A unit that started more than one time shows its last start. systemd
        forgets a stopped unit that nothing needs, so that unit is not in the list. systemctl runs as the
        SSH user.
        raw=True: systemctl sends all properties, also Environment, which can hold a secret. .raw of each
        unit holds them (about 10 KB for each unit). Else .raw is None.

        Returns:
            The units that started, sorted by their start, then by name. The list does not have a unit
            that systemd does not find.

        Raises:
            CommandFailed: systemctl fails.
            JSONError: list-units gives no unit, or a value of systemctl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        listed = self._node.run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--no-pager"]).lines()
        names = [line.split()[0] for line in listed if line.strip()]
        if not names:  # systemd always has units, for example -.mount and init.scope
            raise JSONError(f"{self._node.name}: systemctl list-units: no unit")
        out = self._node.run(["systemctl", "show", *_props_args(raw), "--", *names]).stdout
        found = [u for u in _units(out, raw).values() if u is not None]
        started = [u for u in found if u.activating is not None or u.active is not None]
        return sorted(started, key=lambda u: (_first(u.activating, u.active), u.name))
