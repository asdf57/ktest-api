"""systemd on a node (node.systemd): the boot milestones and the start of each unit."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import _values
from .errors import CommandFailed, JSONError

if TYPE_CHECKING:
    from .node import Node


@dataclass
class Unit:
    """The state of a systemd unit, and its milestones in seconds since the boot (None: never)."""

    name: str
    active_state: str
    sub_state: str
    result: str
    restarts: int
    activating: float | None  # the start of the activation
    main_started: float | None
    active: float | None
    deactivating: float | None  # the start of the stop
    inactive: float | None
    raw: dict[str, str] = field(
        default_factory=dict, compare=False, repr=False
    )  # the properties of systemctl show: all of them with raw=True


@dataclass
class BootTimeline:
    """The milestones of the current boot of the node, all in seconds since the boot."""

    boot_id: str
    uptime: float
    userspace: float | None
    boot_finished: float | None
    units: dict[str, Unit | None]  # by the name that systemd gives (kubelet.service); None: no such unit
    failed: list[str]
    files: dict[str, float | None]
    processes: dict[str, float | None]

    def since(self, start: float | None, end: float | None) -> float | None:
        """The time from `start` to `end`, in seconds.

        Returns:
            end - start, or None if one of them is None.

        Raises:
            Nothing."""
        if start is None or end is None:
            return None
        return end - start


def _props(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value
    return out


_UNIT_PROPS = (
    "Id,LoadState,ActiveState,SubState,Result,NRestarts,InactiveExitTimestampMonotonic,"
    "ExecMainStartTimestampMonotonic,ActiveEnterTimestampMonotonic,ActiveExitTimestampMonotonic,"
    "InactiveEnterTimestampMonotonic"
)


def _units(out: str) -> dict[str, Unit | None]:
    """The units in the output of `systemctl show -p _UNIT_PROPS`, by their Id. A unit that is not found
    has None. Raises JSONError for a number of a wrong form."""
    found: dict[str, Unit | None] = {}
    for block in out.split("\n\n"):
        p = _props(block)
        name = p.get("Id")
        if not name:
            continue
        if p.get("LoadState") == "not-found":
            found[name] = None
            continue
        try:
            found[name] = _unit(name, p)
        except ValueError as e:
            raise JSONError(f"systemctl show {name}: a number of a wrong form: {e}") from e
    return found


def _unit(name: str, p: dict[str, str]) -> Unit:
    return Unit(
        name=name,
        active_state=p.get("ActiveState", ""),
        sub_state=p.get("SubState", ""),
        result=p.get("Result", ""),
        restarts=int(p.get("NRestarts") or 0),
        activating=_usec(p.get("InactiveExitTimestampMonotonic")),
        main_started=_usec(p.get("ExecMainStartTimestampMonotonic")),
        active=_usec(p.get("ActiveEnterTimestampMonotonic")),
        deactivating=_usec(p.get("ActiveExitTimestampMonotonic")),
        inactive=_usec(p.get("InactiveEnterTimestampMonotonic")),
        raw=p,
    )


def _props_args(raw: bool) -> list[str]:
    """The arguments of systemctl show: all properties with raw, else only the ones that Unit reads."""
    return [] if raw else ["-p", _UNIT_PROPS]


def _first(*values: float | None) -> float:
    """The first value that is not None, or 0."""
    return next((v for v in values if v is not None), 0.0)


def _usec(value: str | None) -> float | None:
    if not value or value == "0":
        return None
    return round(int(value) / 1e6, 3)


class Systemd:
    """systemd on a node (node.systemd): the boot milestones and the start of each unit."""

    def __init__(self, node: Node) -> None:
        self._node = node

    def boot_timeline(
        self,
        units: list[str] | None = None,
        files: list[str] | None = None,
        processes: list[str] | None = None,
        raw: bool = False,
    ) -> BootTimeline:
        """The boot milestones: from systemd (the start of a unit, the active state, the failed units), the
        time when a file appeared (mtime), and the start of the oldest process for each name. It runs
        under sudo. With raw=True, each unit has all its properties in .raw.

        Returns:
            The BootTimeline. A unit, a file or a process that is not there has None. A unit has the name
            that systemd gives it: "kubelet" gives the key "kubelet.service".

        Raises:
            InvalidValue: a unit name has a wrong form.
            CommandFailed: systemctl, stat, pgrep or the read of /proc fails.
            JSONError: a value of systemctl or /proc has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        names = [_values.unit_name(u) for u in units or []]
        head = self._node.run(
            "cat /proc/sys/kernel/random/boot_id; cut -d' ' -f1 /proc/uptime; awk '/^btime/ {print $2}' /proc/stat; "
            "systemctl show -p UserspaceTimestampMonotonic -p FinishTimestampMonotonic",
            check=True,
            sudo=True,
        ).stdout.splitlines()
        try:
            boot_id, uptime, btime = head[0], float(head[1]), int(head[2])
        except (IndexError, ValueError) as e:
            raise JSONError(f"{self._node.name}: the boot ID, the uptime and btime: {head[:3]}") from e
        manager = _props("\n".join(head[3:]))
        timeline = BootTimeline(
            boot_id=boot_id,
            uptime=uptime,
            userspace=_usec(manager.get("UserspaceTimestampMonotonic")),
            boot_finished=_usec(manager.get("FinishTimestampMonotonic")),
            units={},
            failed=[],
            files={},
            processes={},
        )
        if names:
            out = self._node.run(["systemctl", "show", *_props_args(raw), "--", *names], check=True, sudo=True).stdout
            timeline.units = _units(out)
        failed = self._node.run(
            ["systemctl", "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager"], sudo=True
        ).stdout
        timeline.failed = [line.split()[0] for line in failed.splitlines() if line.strip()]
        for f in files or []:
            timeline.files[f] = self._file_time(f, btime)
        for name in processes or []:
            timeline.processes[name] = self._process_start(name)
        return timeline

    def _file_time(self, path: str, btime: int) -> float | None:
        """The mtime of the file in seconds since the boot, or None if the file does not exist."""
        res = self._node.run(["stat", "-c", "%Y", "--", path], check=False, sudo=True)
        if not res.ok and "No such file" in res.stderr:
            return None
        if not res.ok:
            raise CommandFailed(self._node.name, f"stat -c %Y -- {path}", res)
        try:
            return float(int(res.stdout) - btime)
        except ValueError as e:
            raise JSONError(f"{self._node.name}: stat -c %Y {path}: not a number: {res.stdout!r}") from e

    def _process_start(self, name: str) -> float | None:
        """The start of the oldest process with the name, in seconds since the boot, or None if there is none."""
        cmd = f"pid=$(pgrep -xo -- {shlex.quote(name)}) || exit 3\nawk '{{print $22}}' /proc/$pid/stat"
        res = self._node.run(cmd, check=False, sudo=True)
        if res.rc == 3 and not res.stderr.strip():
            return None  # pgrep finds no process
        if not res.ok:
            raise CommandFailed(self._node.name, f"pgrep -xo {name}", res)
        try:
            return int(res.stdout) / 100  # from clock ticks (USER_HZ 100) to seconds
        except ValueError as e:
            raise JSONError(f"{self._node.name}: /proc/<pid>/stat of {name}: {res.stdout!r}") from e

    def unit_timeline(self, raw: bool = False) -> list[Unit]:
        """Every unit that started in the current boot, from the start of the boot to now, in the order of the
        start of its activation. These are the units of `systemd-analyze plot`, also the units that started
        after the boot finished (the plot stops there). Also the units that ran and stopped. The times are
        seconds since the boot. A unit that started more than one time shows its last start. systemd
        forgets a stopped unit that nothing needs, so that unit is not in the list. It needs no root.
        Each unit has .raw: the properties that the class reads, or all properties with raw=True (about 10 KB
        for each unit).

        Returns:
            The units.

        Raises:
            CommandFailed: systemctl fails.
            JSONError: a value of systemctl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        listed = self._node.run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--no-pager"]).lines()
        names = [line.split()[0] for line in listed if line.strip()]
        out = self._node.run(["systemctl", "show", *_props_args(raw), "--", *names]).stdout
        found = [u for u in _units(out).values() if u is not None]
        started = [u for u in found if u.activating is not None or u.active is not None]
        return sorted(started, key=lambda u: (_first(u.activating, u.active), u.name))
