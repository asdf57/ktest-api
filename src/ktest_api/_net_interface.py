"""Network interface models, ethtool queries, and ethtool actions for net.py."""

import json
import logging
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import _stderr, _values
from ._json import field_dict, field_int
from ._util import raw_data
from .device import Device, colon_pairs, device_at, raise_if_gone
from .errors import CommandFailed, InvalidValue, JSONError, NotFound
from .limits import refuse_write
from .result import Handle

if TYPE_CHECKING:
    from .net import NetNS
    from .result import Result

log = logging.getLogger("ktest_api")


@dataclass(frozen=True)
class DriverInfo:
    """The driver of an interface, from ethtool -i."""

    driver: str  # the name of the driver, for example "mlx5_core"
    version: str  # the version of the driver; "" if ethtool shows none
    firmware: str  # "" if the driver reports none (ethtool shows "N/A")
    bus: str  # the bus-info of ethtool: a device address ("0000:3b:00.0"), "tun", or "" if none ("N/A")
    raw: dict[str, str] | None = field(
        default=None, compare=False, repr=False
    )  # all the "key: value" lines of ethtool -i


@dataclass(frozen=True)
class LinkInfo:
    """The link state of an interface, from ethtool."""

    speed_mbps: int | None  # None if the speed is unknown
    duplex: str | None  # "full", "half", or None if unknown
    autoneg: bool | None  # True if auto-negotiation is on; None if ethtool does not show it
    up: bool  # "Link detected: yes"
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)  # all the "key: value" lines of ethtool


@dataclass(frozen=True)
class Feature:
    """One offload feature of an interface, from ethtool -k."""

    on: bool  # the feature is on
    fixed: bool  # the driver cannot change it
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Size:
    """A ring size or a queue count of an interface, from ethtool -g or ethtool -l."""

    current: int  # the current hardware setting
    max: int  # the pre-set maximum
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Vxlan:
    """The VXLAN settings of a vxlan interface, from the linkinfo of ip -j -d. A field that ip does not
    show has its empty value."""

    id: int | None  # the VXLAN network identifier (VNI)
    port: int | None  # the UDP destination port, for example 8472 (Flannel) or 4789
    local: str  # the local tunnel address; "" if not set
    remote: str  # the remote or the multicast group address; "" if not set (Flannel uses the FDB)
    device: str  # the underlay interface; "" if not set
    learning: bool  # the interface learns the remote addresses from the packets that arrive
    udp_csum: bool  # the interface computes the UDP checksum of the outer header (IPv4)


@dataclass(frozen=True)
class Interface:
    """A network interface (a Linux net_device) of a node or a pod. The fields come from ip -j -d addr.
    Most methods run ethtool in the same network namespace. driver(), link(), rings(), channels(),
    coalesce(), pause() and module() return None if the driver does not support the question (for
    example rings() on a veth). A method raises NotFound if the interface does not exist any more: the
    question then has no object."""

    name: str
    kind: str  # "vlan", "veth", "bridge", "vxlan", ... ("" for a plain device)
    vlan_id: int | None
    mtu: int
    up: bool
    addresses: list[str]  # IPv4 and IPv6, without prefix length
    mac: str  # the link-layer address; "" if the interface has none
    vxlan: Vxlan | None  # the VXLAN settings; None if the interface is not a vxlan interface
    netns: "NetNS" = field(compare=False, repr=False)
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the object of ip -j -d addr

    def _ethtool_run(self, *args: str, sudo: bool = False) -> "tuple[str, Result]":
        """Run ethtool with args and the interface name in the namespace, with check=False. Returns the
        command as text and the Result. Raises NotFound if ethtool says "No such device" (not "No such
        device or address"): the interface is gone. Raises InvalidValue for a wrong interface name, and
        each error of NetNS.run (NotFound, CommandFailed, JSONError, Unreachable, WaitTimeout)."""
        argv = ["ethtool", *args, _values.ifname(self.name)]
        res = self.netns.run(argv, sudo=sudo, timeout=30, check=False)
        if _stderr.says(res.rc, res.stderr, _stderr.NO_SUCH_DEVICE):
            raise NotFound(f"{self.netns.label}: the interface {self.name} does not exist any more")
        return shlex.join(argv), res

    def _ethtool_optional(self, *args: str) -> str | None:
        """Returns the stdout of ethtool, or None if its stderr has "not supported" (case ignored).
        Raises CommandFailed for another failure of ethtool (also the exit code 127), and each error of
        _ethtool_run."""
        cmd, res = self._ethtool_run(*args)
        if res.ok:
            return res.stdout
        if _stderr.says(res.rc, res.stderr, _stderr.NOT_SUPPORTED):
            return None
        raise CommandFailed(self.netns.node.name, cmd, res)

    def driver(self, raw: bool = False) -> DriverInfo | None:
        """The driver of the interface (ethtool -i).
        raw=True: .raw holds the "key: value" lines of ethtool as a dict. Else .raw is None.

        Returns:
            The DriverInfo, or None if the interface has no driver information: the stderr of ethtool
            has "not supported" (a text match, case ignored), for example for lo. ethtool shows "N/A"
            for no firmware or no bus (a bridge): the field is then "".

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl fails.
            JSONError: the output of ethtool has no driver line, or (in a pod) the output of crictl has a
                wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        out = self._ethtool_optional("-i")
        if out is None:
            return None
        fields = colon_pairs(out)
        if "driver" not in fields:
            raise JSONError(f"{self.netns.label}: ethtool -i {self.name}: the output has no driver: {out[:200]!r}")
        return DriverInfo(
            fields.get("driver", ""),
            fields.get("version", ""),
            _known(fields.get("firmware-version", "")),
            _known(fields.get("bus-info", "")),
            raw=raw_data(raw, fields),
        )

    def link(self, raw: bool = False) -> LinkInfo | None:
        """The link state (ethtool).
        raw=True: .raw holds the "key: value" lines of ethtool as a dict. Else .raw is None.

        Returns:
            The LinkInfo, or None if the interface has no link data: ethtool fails and prints "No data
            available" (a text match, on stdout or stderr), for example for pimreg. A field is None if ethtool does
            not report it.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "No data available", or (in a pod) crictl
                fails.
            JSONError: the output of ethtool has no line "Link detected", or (in a pod) the output of crictl
                has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        cmd, res = self._ethtool_run()
        if _stderr.says(res.rc, res.stdout + res.stderr, _stderr.NO_LINK_DATA) or _stderr.says(
            res.rc, res.stderr, _stderr.NOT_SUPPORTED
        ):
            return None
        if not res.ok:
            raise CommandFailed(self.netns.node.name, cmd, res)
        fields = colon_pairs(res.stdout)
        if fields.get("Link detected") not in ("yes", "no"):
            raise JSONError(f"{self.netns.label}: {cmd}: the output has no line Link detected: {res.stdout[:200]!r}")
        speed = re.match(r"(\d+)Mb/s", fields.get("Speed", ""))
        duplex = fields.get("Duplex", "").split(" ")[0].lower()
        autoneg = fields.get("Auto-negotiation")
        return LinkInfo(
            speed_mbps=int(speed.group(1)) if speed else None,
            duplex=duplex if duplex in ("full", "half") else None,
            autoneg=autoneg == "on" if autoneg in ("on", "off") else None,
            up=fields.get("Link detected") == "yes",
            raw=raw_data(raw, fields),
        )

    def features(self, raw: bool = False) -> dict[str, Feature] | None:
        """The offload features (ethtool -k), for example {"tcp-segmentation-offload": Feature(on=True,
        fixed=False)}.
        raw=True: .raw of each Feature holds its line of ethtool as {name: value}. Else .raw is None.

        Returns:
            The features by name, or None if the driver does not support the question: the stderr of
            ethtool has "not supported" (a text match, case ignored).

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl fails.
            JSONError: the output of ethtool has no feature, or (in a pod) the output of crictl has a wrong
                form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        out = self._ethtool_optional("-k")
        if out is None:
            return None
        found: dict[str, Feature] = {}
        for line in out.splitlines()[1:]:
            name, sep, rest = line.strip().partition(": ")
            if sep and rest.split(" ")[0] in ("on", "off"):
                found[name] = Feature(
                    on=rest.startswith("on"), fixed="[fixed]" in rest, raw=raw_data(raw, {name: rest})
                )
        if not found:
            raise JSONError(f"{self.netns.label}: ethtool -k {self.name}: the output has no feature: {out[:200]!r}")
        return found

    def rings(self, raw: bool = False) -> dict[str, Size] | None:
        """The ring sizes (ethtool -g), for example {"rx": Size(current=1024, max=8192)}. A name with spaces
        gets "-" ("rx-mini").
        raw=True: .raw of each Size holds the two values of ethtool as text. Else .raw is None.

        Returns:
            The ring sizes, or None if the driver does not support the question: the stderr of ethtool
            has "not supported" (a text match, case ignored), or ethtool shows no value that is a number
            (each value is "n/a", for example for mt7921e).

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl
                fails.
            JSONError: the output of ethtool has no "Pre-set maximums" or no "Current hardware settings",
                or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        out = self._ethtool_optional("-g")
        return None if out is None else _sizes(f"{self.netns.label}: ethtool -g {self.name}", out, raw) or None

    def channels(self, raw: bool = False) -> dict[str, Size] | None:
        """The queue counts (ethtool -l), for example {"combined": Size(current=8, max=63)}.
        raw=True: .raw of each Size holds the two values of ethtool as text. Else .raw is None.

        Returns:
            The queue counts, or None if the driver does not support the question: the stderr of ethtool
            has "not supported" (a text match, case ignored), or ethtool shows no value that is a number
            (each value is "n/a", for example for mt7921e).

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl
                fails.
            JSONError: the output of ethtool has no "Pre-set maximums" or no "Current hardware settings",
                or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        out = self._ethtool_optional("-l")
        return None if out is None else _sizes(f"{self.netns.label}: ethtool -l {self.name}", out, raw) or None

    def coalesce(self) -> dict[str, str] | None:
        """The interrupt coalescing settings (ethtool -c), for example {"rx-usecs": "8", "adaptive-rx": "on",
        "cqe-mode-rx": "on"}.

        Returns:
            The settings, or None if the driver does not support the question: the stderr of ethtool
            has "not supported" (a text match, case ignored).

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl
                fails.
            JSONError: the output of ethtool has no setting, or (in a pod) the output of crictl has a wrong
                form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        out = self._ethtool_optional("-c")
        if out is None:
            return None
        found: dict[str, str] = {}
        for line in out.splitlines()[1:]:
            pair = re.fullmatch(r"(.+?) RX:\s*(\S+)\s+TX:\s*(\S+)", line.strip())  # "Adaptive RX: on  TX: off"
            if pair:
                name = pair.group(1).lower().replace(" ", "-")
                found[f"{name}-rx"], found[f"{name}-tx"] = pair.group(2), pair.group(3)
                continue
            name, sep, value = line.partition(":")
            if sep and name.strip():
                found[name.strip()] = value.strip()
        if not found:
            raise JSONError(f"{self.netns.label}: ethtool -c {self.name}: the output has no setting: {out[:200]!r}")
        return found

    def pause(self) -> dict[str, bool] | None:
        """The pause frame settings (ethtool -a), for example {"autonegotiate": False, "rx": True, "tx": True}.

        Returns:
            The settings, or None if the driver does not support the question: the stderr of ethtool
            has "not supported" (a text match, case ignored).

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl
                fails.
            JSONError: the output of ethtool has no setting of on or off, or (in a pod) the output of crictl
                has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        out = self._ethtool_optional("-a")
        if out is None:
            return None
        found = {k.lower(): v == "on" for k, v in colon_pairs(out).items() if v in ("on", "off")}
        if not found:
            raise JSONError(f"{self.netns.label}: ethtool -a {self.name}: the output has no setting: {out[:200]!r}")
        return found

    def stats(self, raw: bool = False) -> "InterfaceStats":
        """The counters of the interface: the counters of the kernel (ip -j -s -s link show dev <name>) and
        the counters of the driver (ethtool -S <name>). Both run as the SSH user: they read and need no
        root. In a pod, they run under sudo (nsenter).
        raw=True: .raw holds {"ip": the object of ip, "ethtool": the output of ethtool}. Else .raw is None.

        Returns:
            The InterfaceStats. .driver is None if the driver has no counters: the stderr of ethtool has
            "not supported" or "no stats available" (a text match, case ignored), for example for a vxlan
            interface.

        Raises:
            NotFound: the interface does not exist any more (ip says "does not exist", or ethtool says "No
                such device"), or the namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ip or ethtool fails for another cause, or (in a pod) crictl fails.
            JSONError: the output of ip is not JSON or has a wrong form, or (in a pod) the output of
                crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        argv = ["ip", "-j", "-s", "-s", "link", "show", "dev", _values.ifname(self.name)]
        res = self.netns.run(argv, timeout=30, check=False)
        if _stderr.says(res.rc, res.stderr, _stderr.NO_IP_DEVICE):
            raise NotFound(f"{self.netns.label}: the interface {self.name} does not exist any more")
        if not res.ok:
            raise CommandFailed(self.netns.label, shlex.join(argv), res)
        link = next(iter(res.json_list()), {})
        cmd, driver = self._ethtool_run("-S")
        if not driver.ok and not _stderr.says(driver.rc, driver.stderr, _stderr.NO_DRIVER_STATS):
            raise CommandFailed(self.netns.node.name, cmd, driver)
        driver_stats: dict[str, int] | None = None
        if driver.ok:
            driver_stats = {}
            for k, v in colon_pairs(driver.stdout).items():
                parsed = _parse_int(v)
                if parsed is not None:
                    driver_stats[k] = parsed
            if not driver_stats and driver.stdout.strip():
                raise JSONError(f"{self.netns.label}: {cmd}: the output has no counter: {driver.stdout[:200]!r}")
        return InterfaceStats(
            name=self.name,
            kernel=_kernel_counters(link, f"{self.netns.label}: ip -s link {self.name}"),
            driver=driver_stats,
            raw=raw_data(raw, {"ip": link, "ethtool": driver.stdout}),
        )

    def module(self) -> dict[str, str] | None:
        """The data of the plugged transceiver module (ethtool -m, under sudo).

        Returns:
            The module data, or None if the interface has no module or the driver does not support the
            question: the stderr of ethtool has "not supported", "Input/output error" or "No such device
            or address" (a text match).

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for another cause, or (in a pod) crictl fails.
            JSONError: the output of ethtool has no "key: value" line, or (in a pod) the output of crictl has
                a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        cmd, res = self._ethtool_run("-m", sudo=True)
        if res.ok and not colon_pairs(res.stdout):
            raise JSONError(f"{self.netns.label}: {cmd}: the output has no field: {res.stdout[:200]!r}")
        if res.ok:
            return colon_pairs(res.stdout)
        if _stderr.says(res.rc, res.stderr, _stderr.NO_MODULE):
            return None
        raise CommandFailed(self.netns.node.name, cmd, res)

    def device(self, raw: bool = False) -> Device | None:
        """The hardware behind the interface: its PCI function (or other bus device).
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The Device, or None for an interface that exists and has no device (veth, bridge, vxlan, lo),
            and for an interface in a pod or in the namespace of a process (nothing runs).

        Raises:
            NotFound: the interface does not exist any more: /sys/class/net/<name> is not there.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: find or grep fails when it reads /sys, or `stat` fails.
            JSONError: the numa_node of the device is not a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        if self.netns.pod is not None or self.netns.pid is not None:
            return None
        path = f"/sys/class/net/{_values.ifname(self.name)}"
        found = device_at(self.netns.node, f"{path}/device", raw)
        if found is None:
            raise_if_gone(self.netns.node, path, f"the interface {self.name}")
        return found

    def set_feature(self, name: str, on: bool) -> Handle:
        """Turn one offload feature of the interface on or off. It needs root: it runs the exact command
        `ethtool -K <interface> <name> on|off` under sudo. The name is a name of features(), for example
        "generic-receive-offload" or "tx-checksum-ip-generic".
        1. Limits.read_only refuses the call first.
        2. The checks of the values.
        3. features() reads the old value. If it is the given value, nothing changes. This is also true for a
           fixed feature.
        4. The change.

        Returns:
            A Handle. Its undo() sets the old value with the same command. If the value did not change, undo()
            does nothing. undo() raises NotFound, CommandFailed, Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: the name has a wrong form (nothing runs), or the feature is fixed and has the other
                value: the driver cannot change it (nothing changes).
            TypeError: name is not a str, or on is not a bool. Nothing runs.
            NotFound: the interface has no feature of the name, or the driver shows no features (nothing
                changes), or the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            CommandFailed: ethtool fails, for example "Could not change any device features", or (in a pod)
                crictl fails.
            JSONError: the output of ethtool -k has no feature, or (in a pod) the output of crictl has a
                wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.netns.node.limits, self.netns.label, "set_feature()")
        _values.feature_name(name)
        _values.boolean(on, "on")
        old = (self.features() or {}).get(name)
        if old is None:
            raise NotFound(f"{self.netns.label}: the interface {self.name} has no feature {name}")
        if old.on == on:
            return Handle()
        if old.fixed:
            raise InvalidValue(
                f"{self.netns.label}: {self.name}: the feature {name} is fixed: the driver cannot change it"
            )
        self._ethtool_change(["-K", self.name, name, "on" if on else "off"])
        return Handle(lambda: self._ethtool_change(["-K", self.name, name, "on" if old.on else "off"]))

    def set_rings(self, rx: int | None = None, tx: int | None = None) -> Handle:
        """Set the ring sizes of the interface. It needs root: it runs the exact command
        `ethtool -G <interface> [rx <rx>] [tx <tx>]` under sudo, with the given sizes only. Give rx, tx or
        both. A driver can stop and start the queues of the interface for the change.
        1. Limits.read_only refuses the call first.
        2. The checks of the values.
        3. rings() reads the old sizes and the maximums. If each given size is the current size, nothing
           changes.
        4. The change.

        Returns:
            A Handle. Its undo() sets the old sizes of the same rings with the same command. If no size changed,
            undo() does nothing. undo() raises NotFound, CommandFailed, Unreachable or WaitTimeout as the
            change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: no size, or a size is less than 1 (nothing runs), or a size is more than the maximum
                of rings() (nothing changes).
            TypeError: rx or tx is not an int or None. Nothing runs.
            NotFound: the driver shows no size of the ring (nothing changes), or the interface does not exist
                any more (ethtool says "No such device"), or the namespace is of a pod that has no ready sandbox
                now.
            CommandFailed: ethtool fails, or (in a pod) crictl fails.
            JSONError: the output of ethtool -g has a wrong form, or (in a pod) the output of crictl has a wrong
                form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.netns.node.limits, self.netns.label, "set_rings()")
        wanted = {"rx": _values.optional_count(rx, "rx"), "tx": _values.optional_count(tx, "tx")}
        return self._set_sizes("-G", "set_rings()", wanted, self.rings)

    def set_channels(
        self, rx: int | None = None, tx: int | None = None, other: int | None = None, combined: int | None = None
    ) -> Handle:
        """Set the queue counts of the interface. It needs root: it runs the exact command
        `ethtool -L <interface> [rx <rx>] [tx <tx>] [other <other>] [combined <combined>]` under sudo, with the
        given counts only. Give at least one count. The driver checks the combination, for example that
        combined is 1 or more.
        1. Limits.read_only refuses the call first.
        2. The checks of the values.
        3. channels() reads the old counts and the maximums. If each given count is the current count, nothing
           changes.
        4. The change.

        Returns:
            A Handle. Its undo() sets the old counts of the same queues with the same command. If no count
            changed, undo() does nothing. undo() raises NotFound, CommandFailed, Unreachable or WaitTimeout as
            the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: no count, or a count is less than 0 (nothing runs), or a count is more than the
                maximum of channels() (nothing changes).
            TypeError: a count is not an int or None. Nothing runs.
            NotFound: the driver shows no count of the queue (for example rx with only combined queues), and
                nothing changes; or the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            CommandFailed: ethtool fails, for example "Invalid argument", or (in a pod) crictl fails.
            JSONError: the output of ethtool -l has a wrong form, or (in a pod) the output of crictl has a
                wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.netns.node.limits, self.netns.label, "set_channels()")
        wanted = {
            "rx": _values.optional_count(rx, "rx", minimum=0),
            "tx": _values.optional_count(tx, "tx", minimum=0),
            "other": _values.optional_count(other, "other", minimum=0),
            "combined": _values.optional_count(combined, "combined", minimum=0),
        }
        return self._set_sizes("-L", "set_channels()", wanted, self.channels)

    def _set_sizes(
        self, option: str, call: str, wanted: dict[str, int | None], read: "Callable[[], dict[str, Size] | None]"
    ) -> Handle:
        """Set the given sizes with `ethtool <option> <interface> <name> <size> ...` after the check against the
        old sizes of read(). Returns the Handle that sets the old sizes, or a Handle that does nothing if each given
        size is the current size (ethtool runs no change). Raises InvalidValue for no size or a
        size over the maximum, NotFound for a size that the driver does not show, and each error of read() and
        of _ethtool_change()."""
        given = {key: value for key, value in wanted.items() if value is not None}
        if not given:
            raise InvalidValue(f"{call}: give at least one of {', '.join(wanted)}")
        sizes = read() or {}
        for key, value in given.items():
            if key not in sizes:
                raise NotFound(f"{self.netns.label}: {self.name}: ethtool {option.lower()} shows no {key}")
            if value > sizes[key].max:
                raise InvalidValue(f"{self.netns.label}: {self.name}: {key} {value}: the maximum is {sizes[key].max}")
        if all(sizes[key].current == value for key, value in given.items()):
            return Handle()
        self._ethtool_change([option, self.name, *_pairs(given)])
        old = {key: sizes[key].current for key in given}
        return Handle(lambda: self._ethtool_change([option, self.name, *_pairs(old)]))

    def _ethtool_change(self, args: list[str]) -> None:
        """Run `ethtool <args>` in the namespace under sudo. Returns nothing. Raises NotFound if ethtool says
        "No such device", CommandFailed if it fails for another cause, InvalidValue for a wrong interface name,
        and each error of NetNS.run."""
        _values.ifname(self.name)
        argv = ["ethtool", *args]
        log.info("%s: %s", self.netns.label, shlex.join(argv))
        res = self.netns.run(argv, sudo=True, timeout=60, check=False)
        if _stderr.says(res.rc, res.stderr, _stderr.NO_SUCH_DEVICE):
            raise NotFound(f"{self.netns.label}: the interface {self.name} does not exist any more")
        if not res.ok:
            raise CommandFailed(self.netns.label, shlex.join(argv), res)


def _pairs(sizes: dict[str, int]) -> list[str]:
    """Returns the arguments "<name> <size>" of ethtool -G or -L, in the order of the dict. Raises nothing."""
    return [part for key, value in sizes.items() for part in (key, str(value))]


@dataclass(frozen=True)
class InterfaceStats:
    """The counters of a network interface. The kernel counts for each interface. The driver counts more,
    for example the drops of the hardware (rx_missed) and of each queue."""

    name: str
    # The counters of the kernel, from stats64 of ip -s -s: "rx_" or "tx_" and the name of ip, for example
    # "rx_bytes", "rx_dropped", "rx_missed_errors", "tx_errors", "tx_carrier_changes".
    kernel: dict[str, int]
    driver: dict[str, int] | None  # the counters of ethtool -S; None if the driver has none
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # {"ip": ..., "ethtool": ...}


def _kernel_counters(link: dict[str, Any], what: str) -> dict[str, int]:
    """Returns the counters of stats64 of an object of ip -j -s link, as "rx_<name>" and "tx_<name>". Raises
    JSONError if stats64 is missing or not an object, or a counter is not a whole number."""
    stats = field_dict(link, what, "stats64")
    if not stats:
        raise JSONError(f"{what}: the output has no stats64: {json.dumps(link)[:200]}")
    return {
        f"{direction}_{name}": field_int(value, what, f"{direction}.{name}")
        for direction in ("rx", "tx")
        for name, value in field_dict(stats, what, direction).items()
    }


def _known(value: str) -> str:
    """Returns the value of an ethtool field, or "" for "N/A" (ethtool shows it for no value). Raises
    nothing."""
    return "" if value == "N/A" else value


def _parse_int(text: str) -> int | None:
    """Returns text as an int if it is an ASCII integer, else None. Raises nothing."""
    if not text.isascii():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _sizes(what: str, text: str, raw: bool = False) -> dict[str, Size]:
    """Returns the Sizes in the two sections of ethtool -g and -l: "Pre-set maximums" and "Current
    hardware settings". The function skips a name with no maximum, and a value that is not a number ("n/a").
    raw=True: .raw holds the two values. Else .raw is None. Raises JSONError if the text does not have both
    sections. `what` names the command in the message."""
    maxes: dict[str, int] = {}
    current: dict[str, int] = {}
    section: dict[str, int] | None = None
    sections = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Pre-set maximums"):
            section = maxes
            sections |= 1
        elif stripped.startswith("Current hardware settings"):
            section = current
            sections |= 2
        elif section is not None:
            key, sep, value = stripped.partition(":")
            if sep and value.strip().isdigit():
                section[key.strip().lower().replace(" ", "-")] = int(value.strip())
    if sections != 3:
        raise JSONError(f"{what}: the output has no Pre-set maximums or no Current hardware settings: {text[:200]!r}")
    return {
        k: Size(v, maxes[k], raw_data(raw, {"current": str(v), "max": str(maxes[k])}))
        for k, v in current.items()
        if k in maxes
    }
