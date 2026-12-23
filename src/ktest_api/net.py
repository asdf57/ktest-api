"""Network namespaces and network checks. A node has a host network namespace (node.netns). A pod
has one network namespace (Platform.pod_netns(pod)), which ktest-api enters from the node of the pod:

    a, b = (api.pod_netns(p) for p in api.k8s.pods("demo"))
    a.probe(b).run().expect_reachable()                             # ping from a's netns to b's IP
    a.probe(b).run().expect_path(arrives_on="eth0")                 # tcpdump sees it on b's eth0
    node.netns.probe(other.netns.at("eth0.100")).via("eth0.100").run().expect_unreachable()
    node.netns.tc("eth0").expect_filter("ingress", kind="flower", match={"keys": {"ip_proto": "icmp"}}, offloaded=False)
    api.pod_netns(pod).dns("kubernetes.default.svc.cluster.local").rcode  # "NOERROR"

The commands use the tools of the node (ip, ping, tcpdump, tc, dig). Thus they work in each pod, also
in a pod whose image has no shell.
"""

import collections
import ipaddress
import json
import logging
import math
import re
import shlex
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, override

import yaml

from . import _stderr, _values
from ._json import dig, field_dict, field_int, field_list, items, json_object, plain
from ._util import raw_data, seconds
from .device import Device, colon_pairs, device_at, raise_if_gone
from .errors import CommandFailed, Error, InvalidValue, JSONError, NotFound
from .limits import refuse_write
from .result import Handle

if TYPE_CHECKING:
    from ._util import Duration
    from .cri import Inspect
    from .kubernetes import Pod
    from .node import Node
    from .result import Result

log = logging.getLogger("ktest_api")

# ping sends the echo requests 0.2 s apart. ping waits this many seconds for each reply.
REPLY_WAIT = 2
# The MTU range of expect_mtu(): the least MTU of IPv4 (RFC 791), and the most size of an IP packet.
MIN_MTU = 68
MAX_MTU = 65535
# The most pid of Linux (PID_MAX_LIMIT of a 64-bit kernel).
PID_MAX = 4194304
# Runs one tcpdump on each interface that is up, all at the same time, and writes each line with its
# interface first. "$1" is the seconds to listen, "$2" the count of packets, "$3" the filter. This is
# the one command of ktest-api that needs a shell: the listeners must run in parallel, and one SSH
# session for each interface can go over the MaxSessions limit of sshd. The text is fixed: the values
# are arguments, not parts of the script. tcpdump captures only the first 96 bytes of a packet (-s 96):
# the headers. It needs no more for its line. The names come from /proc/net/dev (the interfaces of the
# namespace of the shell): a name can have "@", "*" or "\", but no ":" and no space. `ip -o link` adds
# "@<parent>" to a name, so it does not give the exact name. set -f stops the expansion of "*" in a name.
TCPDUMP_EACH = r"""command -v tcpdump > /dev/null || { echo 'tcpdump is not installed'; exit 0; }
set -f
for i in $(awk -F: 'NR > 2 {gsub(/[ \t]/, "", $1); print $1}' /proc/net/dev); do
  [ -n "$(ip -o link show dev "$i" up 2> /dev/null)" ] || continue
  timeout "$1" tcpdump -i "$i" -nn -l -q -s 96 -c "$2" "$3" 2>&1 |
    while IFS= read -r line; do printf '%s %s\n' "$i" "$line"; done &
done
wait"""


@dataclass(frozen=True)
class Expectation:
    """The result of an expect_* method: a named statement about the platform, true or false, with
    the evidence. It records nothing. A test framework records it (ktest: t.check(expectation))."""

    name: str
    ok: bool
    node: str | None = None
    evidence: Any = None

    def __bool__(self) -> bool:
        """Returns ok. Raises nothing."""
        return self.ok


def _expect(name: str, ok: object, node: str | None, evidence: Any) -> Expectation:
    """Returns an Expectation with ok as a bool and the evidence as plain JSON. Raises nothing."""
    return Expectation(name, bool(ok), node, plain(evidence))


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
        if not _is_host(self.netns):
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
            JSONError: the output of ethtool -l has a wrong form, or (in a pod) the output of crictl has a wrong
                form.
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


def parse_iptables_save(text: str) -> dict[str, list[str]]:
    """Read the iptables-save output of one table.

    Returns:
        The rules by chain. A chain with no rules has an empty list. Empty text gives {}: the nft backend of
        iptables-save writes nothing for a table that nftables does not have.

    Raises:
        JSONError: a line has a wrong form: not a comment ("#"), a table ("*"), a chain (":"), a rule
            ("-A ") or COMMIT."""
    chains: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.startswith(":"):
            chains.setdefault(line[1:].split(" ", 1)[0], [])
        elif line.startswith("-A "):
            chain, _, rule = line[3:].partition(" ")
            chains.setdefault(chain, []).append(rule)
        elif not (line.startswith(("#", "*")) or line in ("COMMIT", "")):
            raise JSONError(f"iptables-save: a line of a wrong form: {line[:100]!r}")
    return chains


@dataclass(frozen=True)
class NftTable:
    """A table of nftables."""

    family: str  # "ip", "ip6", "inet", "arp", "bridge" or "netdev"
    name: str
    handle: int | None


@dataclass(frozen=True)
class NftChain:
    """A chain of nftables. A base chain has a type, a hook, a priority and a policy. A regular chain has
    none: the fields are "" and None."""

    family: str
    table: str
    name: str
    handle: int | None
    type: str  # "filter", "nat" or "route"; "" for a regular chain
    hook: str  # "prerouting", "input", "forward", "output", "postrouting", "ingress", ...; "" for a regular chain
    priority: int | None  # None for a regular chain
    policy: str  # "accept" or "drop"; "" for a regular chain
    rule_count: int  # the rules of the chain in the ruleset


@dataclass(frozen=True)
class NftRule:
    """A rule of nftables. expr is a short text of the expressions of the rule, in their order. It is
    not the exact syntax of nft. NftRuleset.raw has the expressions as nft gives them."""

    family: str
    table: str
    chain: str
    handle: int | None
    expr: str  # for example "ip daddr 172.22.0.1 counter jump DOCKER_OUTPUT"
    packets: int | None  # the counter of the rule; None if the rule has no counter
    bytes: int | None
    comment: str  # "" if the rule has no comment


@dataclass(frozen=True)
class NftRuleset:
    """The nftables ruleset of a network namespace (nft -j list ruleset), in the order of nft. A rule
    that iptables-nft made has "xt" expressions: nft shows only their names."""

    tables: list[NftTable]
    chains: list[NftChain]
    rules: list[NftRule]
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the output of nft -j

    @classmethod
    def from_raw(cls, obj: dict[str, Any], raw: bool = False) -> "NftRuleset":
        """The ruleset of the output of nft -j list ruleset. Sets, maps and other objects are only in .raw.
        raw=True: .raw holds the output. Else .raw is None.

        Returns:
            The NftRuleset. An empty ruleset gives empty lists.

        Raises:
            JSONError: the output has a wrong form, for example no list "nftables", or a handle that is not
                a number.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        what = "nft -j list ruleset"
        if not isinstance(json_object(obj, what).get("nftables"), list):
            raise JSONError(f"{what}: the output has no list nftables: {str(obj)[:100]!r}")
        objects = field_list(obj, what, "nftables")
        rules = [_nft_rule(o["rule"], what) for o in objects if isinstance(o.get("rule"), dict)]
        counts = collections.Counter((r.family, r.table, r.chain) for r in rules)
        tables = [
            NftTable(str(t.get("family") or ""), str(t.get("name") or ""), _nft_int(t, "handle", what))
            for t in (o["table"] for o in objects if isinstance(o.get("table"), dict))
        ]
        chains = [_nft_chain(o["chain"], counts, what) for o in objects if isinstance(o.get("chain"), dict)]
        return cls(tables, chains, rules, raw=raw_data(raw, obj))


def _nft_int(obj: dict[str, Any], key: str, what: str) -> int | None:
    """Returns the number at key of an object of nft, or None if it is missing. Raises JSONError if it is
    not a whole number."""
    value = obj.get(key)
    return field_int(value, what, key) if value is not None else None


def _nft_chain(chain: dict[str, Any], counts: Mapping[tuple[str, str, str], int], what: str) -> NftChain:
    """Returns the NftChain of a chain object of nft. counts has the rules by family, table and chain.
    Raises JSONError if a number has a wrong type."""
    family, table, name = (str(chain.get(k) or "") for k in ("family", "table", "name"))
    return NftChain(
        family=family,
        table=table,
        name=name,
        handle=_nft_int(chain, "handle", what),
        type=str(chain.get("type") or ""),
        hook=str(chain.get("hook") or ""),
        priority=_nft_int(chain, "prio", what),
        policy=str(chain.get("policy") or ""),
        rule_count=counts.get((family, table, name), 0),
    )


def _nft_rule(rule: dict[str, Any], what: str) -> NftRule:
    """Returns the NftRule of a rule object of nft. The first counter expression gives packets and bytes.
    Raises JSONError if the expressions are not a list of objects, or a number has a wrong type."""
    exprs = field_list(rule, what, "expr")
    counter = next((e["counter"] for e in exprs if isinstance(e.get("counter"), dict)), None)
    return NftRule(
        family=str(rule.get("family") or ""),
        table=str(rule.get("table") or ""),
        chain=str(rule.get("chain") or ""),
        handle=_nft_int(rule, "handle", what),
        expr=" ".join(_nft_expr(e) for e in exprs),
        packets=_nft_int(counter, "packets", what) if counter is not None else None,
        bytes=_nft_int(counter, "bytes", what) if counter is not None else None,
        comment=str(rule.get("comment") or ""),
    )


# The expressions of nft that are a verdict, a counter or a statement with no argument to show.
NFT_WORDS = ("accept", "drop", "return", "continue", "counter", "masquerade", "notrack", "queue", "reject")


def _nft_expr(expr: dict[str, Any]) -> str:
    """Returns a short text of one expression of a rule of nft, for example "tcp dport 22", "jump X",
    "xt match comment". An expression of an unknown form gives its name and its value as JSON. Raises
    nothing."""
    name, value = next(iter(expr.items()), ("", None))
    if name == "match" and isinstance(value, dict):
        op = value.get("op") or "=="
        words = [_nft_value(value.get("left")), "" if op in ("==", "in") else str(op), _nft_value(value.get("right"))]
        return " ".join(w for w in words if w)
    if name in ("jump", "goto") and isinstance(value, dict):
        return f"{name} {value.get('target') or ''}"
    if name == "xt" and isinstance(value, dict):
        return f"xt {value.get('type') or ''} {value.get('name') or ''}"
    if name == "mangle" and isinstance(value, dict):
        return f"{_nft_value(value.get('key'))} set {_nft_value(value.get('value'))}"
    if name in NFT_WORDS:
        return name
    return f"{name} {_nft_value(value)}"


def _nft_value(value: Any) -> str:
    """Returns a short text of a value of an expression of nft: a payload ("ip daddr"), a meta key ("meta
    l4proto"), a ct key ("ct state"), a prefix ("10.0.0.0/8"), a range ("1-2"), a set ("{ a, b }"), or
    the value as JSON. Raises nothing."""
    if isinstance(value, list):
        return "{ " + ", ".join(_nft_value(v) for v in value) + " }"
    if not isinstance(value, dict):
        return str(value) if value is not None else ""
    if isinstance(value.get("payload"), dict):
        payload = value["payload"]
        where = payload.get("protocol") or payload.get("base") or ""
        return f"{where} {payload.get('field') or payload.get('offset') or ''}"
    for key in ("meta", "ct"):
        if isinstance(value.get(key), dict):
            return f"{key} {value[key].get('key') or ''}"
    if isinstance(value.get("prefix"), dict):
        return f"{_nft_value(value['prefix'].get('addr'))}/{value['prefix'].get('len')}"
    if isinstance(value.get("range"), list):
        return "-".join(_nft_value(v) for v in value["range"])
    if "set" in value:
        return _nft_value(value["set"])
    return json.dumps(value, separators=(",", ":"))


class NetNS:
    """A network namespace: the host namespace of a node (node.netns), the namespace of a pod
    (Platform.pod_netns(pod)), or the namespace of a process (node.netns_of(pid)). The commands run on the node,
    with the tools of the node. They enter the namespace of a pod or a process with nsenter, as root. Thus a pod
    or a container needs no tools."""

    def __init__(self, node: "Node", pod: "Pod | None" = None, pid: int | None = None) -> None:
        """The host namespace of node, the namespace of pod on node, or the namespace of the process pid on node.
        Give pod, pid or neither. Nothing runs. Raises InvalidValue if both pod and pid are given, or if pid is
        not 1 to PID_MAX, and TypeError if pid is not an int or None."""
        if pod is not None and pid is not None:
            raise InvalidValue("give pod or pid for NetNS, not both")
        if pid is not None:
            _values.number_in(pid, "pid", 1, PID_MAX)
        self.node = node  # the node that the namespace is on
        self.pod = pod  # the pod of the namespace; None for the host namespace and for a process
        self.pid = pid  # the process of the namespace (node.netns_of); None for the host namespace and for a pod
        self.label = node.name  # the name in check names and in the log
        if pod is not None:
            self.label = pod.label
        elif pid is not None:
            self.label = f"{node.name}/pid:{pid}"

    @override
    def __repr__(self) -> str:
        """Returns "NetNS(<label>)". Raises nothing."""
        return f"NetNS({self.label})"

    def run(
        self,
        argv: list[str],
        sudo: bool = False,
        timeout: "Duration" = 60,
        stdin: str | None = None,
        check: bool = True,
    ) -> "Result":
        """Run argv in the namespace, as exact arguments. A shell is ["sh", "-c", script]. In the namespace of
        a pod or a process, the command runs under sudo, because nsenter needs root. The method finds the ready
        sandbox of the pod and its pid on each call. Thus it follows a new sandbox and never uses an old pid.

        Returns:
            The Result: rc, stdout, stderr and the duration. With check=False, also when the exit code
            is not 0.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), crictl inspectp gives no pid for the sandbox, or the process of the namespace does not
                exist (nsenter cannot open /proc/<pid>/ns/net).
            CommandFailed: check=True and the exit code is not 0, or (in a pod) crictl fails when it
                finds the sandbox.
            InvalidValue: `timeout` is not a duration. The command does not run.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in `timeout`, or crictl does not end in time.
            TypeError: sudo or check is not a bool, or argv is not a list of str (a str is not a list: it
                would run in a shell). Nothing runs."""
        _values.boolean(sudo, "sudo")
        _values.boolean(check, "check")
        argv = _values.texts(argv, "argv")  # a str would run in a shell on the host: argv is exact arguments
        for part in argv:
            _values.plain_text(part, f"{self.label}: argv")
        seconds(timeout)
        if _is_host(self):
            return self.node.run(argv, sudo=sudo, timeout=timeout, stdin=stdin, check=check)
        pid = _netns_pid(self)
        res = self.node.run(_nsenter_argv(pid, argv), sudo=True, timeout=timeout, stdin=stdin, check=False)
        if _stderr.says(res.rc, res.stderr, _stderr.NO_NETNS_PROCESS):
            raise NotFound(f"{self.label}: the process {pid} of the namespace does not exist: {res.stderr.strip()}")
        if check and not res.ok:
            raise CommandFailed(self.label, shlex.join(argv), res)
        return res

    def iptables(self, table: _values.Table = "filter") -> dict[str, list[str]]:
        """The IPv4 iptables rules of one table in the namespace, by chain, in the order of iptables-save. A
        chain without rules has an empty list. A rule is the text after "-A <chain> ". It runs the exact
        command `iptables-save -t <table>` under sudo.

        Returns:
            The rules by chain.

        Raises:
            InvalidValue: table is not an iptables table. Nothing runs.
            TypeError: table is not a str. Nothing runs.
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: iptables-save fails, or (in a pod) crictl fails.
            JSONError: a line of iptables-save has a wrong form, or (in a pod) the output of crictl has a wrong
                form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        return parse_iptables_save(self.run(["iptables-save", "-t", _values.table(table)], sudo=True).stdout)

    def nftables(self, raw: bool = False) -> NftRuleset:
        """The nftables ruleset of the namespace: the tables, the chains and the rules with their counters.
        It runs the exact command `nft -j list ruleset` under sudo: nft needs root to read the ruleset.
        raw=True: .raw holds the output of nft. Else .raw is None.

        Returns:
            The NftRuleset. A namespace with no nftables rules gives empty lists.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: nft fails (for example nft is not installed), or (in a pod) crictl fails.
            JSONError: the output of nft is not JSON or has a wrong form, or (in a pod) the output of
                crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        out = self.run(["nft", "-j", "list", "ruleset"], sudo=True, timeout=30)
        return NftRuleset.from_raw(out.json(), raw)

    def interfaces(self, raw: bool = False) -> list[Interface]:
        """The interfaces of the namespace (ip -j -d addr). In the host namespace, ip runs as the SSH user.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The interfaces. The list is empty if ip shows none.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ip fails, or (in a pod) crictl fails.
            JSONError: the output of ip is not JSON, or has a wrong form (for example an interface
                with no name or no mtu), or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        links = self.run(["ip", "-j", "-d", "addr", "show"], timeout=30).json_list()
        try:
            return [_interface(link, self, raw) for link in links]
        except (KeyError, TypeError, ValueError) as e:
            raise JSONError(f"{self.label}: ip -j addr: unexpected output: {e!r}") from e

    def interface(self, name: str, raw: bool = False) -> Interface | None:
        """One interface of the namespace, from ip -j -d addr.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The Interface, or None if the namespace has no interface with this name.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ip fails, or (in a pod) crictl fails.
            JSONError: the output of ip is not JSON, or has a wrong form, or (in a pod) the output of
                crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            TypeError: raw is not a bool, or name is not a str. Nothing runs."""
        _values.boolean(raw, "raw")
        _values.ifname(name)
        return next((i for i in self.interfaces(raw) if i.name == name), None)

    def address_of(self, ifname: str | None = None) -> str | None:
        """The first IPv4 address of interface `ifname`, or by default of the first interface that has one
        (eth0 for a pod).

        Returns:
            The address. None if the interface `ifname` does not exist or has no IPv4 address, or, with no
            ifname, if no interface has one.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ip fails, or (in a pod) crictl fails.
            JSONError: the output of ip is not JSON, or has a wrong form, or (in a pod) the output of
                crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            InvalidValue: the interface name has a wrong form (for example ""). Nothing runs.
            TypeError: ifname is not a str or None. Nothing runs."""
        if ifname is not None:
            _values.ifname(ifname)
        for interface in self.interfaces():
            if ifname is not None and interface.name != ifname:
                continue
            ipv4 = [address for address in interface.addresses if ":" not in address]
            if ipv4:
                return ipv4[0]
        return None

    def at(self, ifname: str) -> "Target":
        """This namespace, addressed through one of its interfaces: probe(other.netns.at("eth0.100")).
        Nothing runs yet: the run() of the probe reads the IPv4 address of the interface.

        Returns:
            The Target.

        Raises:
            InvalidValue: the interface name has a wrong form.
            TypeError: ifname is not a str."""
        return Target(self, "", _values.ifname(ifname))

    def probe(self, destination: "NetNS | Target | str") -> "Probe":
        """Start building a probe from this namespace. Its run() sends it. The destination is a namespace (its
        first IPv4 address), a Target (other.at(ifname)) or an IP address. Nothing runs yet.

        Returns:
            The Probe. It sends nothing yet.

        Raises:
            InvalidValue: the destination is a str that is not an IP address.
            TypeError: the destination is not a NetNS, a Target or a str."""
        return Probe(self, _target(destination))

    def dns(self, name: str, type: _values.DnsType = "A", server: str | None = None, raw: bool = False) -> "DnsAnswer":
        """Send one DNS query from this namespace, with dig of the node. The node needs dig (the Debian package
        bind9-dnsutils). dig waits 2 s for a reply and sends the query at most two times (+time=2 +tries=2).
        A measurement: a reply of NXDOMAIN or no reply is data in the answer.

        The server: with server=None, the first DNS server that kubelet gives the pod (crictl inspectp,
        info.config.dns_config.servers). In the host namespace and in the namespace of a process, server=None
        lets dig use /etc/resolv.conf of the node. In a pod or a process namespace, dig runs under sudo
        (nsenter). In the host namespace, it runs as the SSH user.
        raw=True: .raw holds what the source sent (the last YAML document of dig). Else .raw is None.

        Returns:
            The DnsAnswer. Its rcode is the status of the reply ("NOERROR", "NXDOMAIN", "SERVFAIL", ...), or
            "timeout" if no server replies (dig exits 9).

        Raises:
            InvalidValue: name is not a DNS name, type is not A, AAAA, SRV or PTR, or server is not an IP
                address: nothing runs. Also: kubelet gives the pod a DNS server that is not an IP address.
            TypeError: raw is not a bool, or name or type is not a str, or server is not a str or None. Nothing runs.
            NotFound: the namespace is of a pod that has no ready sandbox now, crictl inspectp gives no pid
                for the sandbox, or (with server=None) kubelet gives the pod no DNS server.
            CommandFailed: dig is not installed on the node, dig fails for another cause (an exit code that
                is not 0 or 9), or (in a pod) crictl fails.
            JSONError: the output of dig is not YAML or (with exit code 0) has no reply, or (in a pod) the
                output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: dig does not end in time."""
        _values.boolean(raw, "raw")
        name = _values.dns_name(name)
        type = _values.dns_type(type)
        if server is not None:
            server = _values.ip_address(server)
        argv = ["dig", "+yaml", "+time=2", "+tries=2", "-t", type]
        if self.pod is None:
            cmd = [*argv, *([f"@{server}"] if server else []), name]
            res = self.run(cmd, timeout=30, check=False)
        else:
            sandbox = _ready_sandbox(self.node, self.pod, raw=server is None)
            server = server or _pod_dns_server(sandbox, self.label)
            cmd = _nsenter_argv(sandbox.pid or 0, [*argv, f"@{server}", name])
            res = self.node.run(cmd, sudo=True, timeout=30, check=False)
            if _stderr.says(res.rc, res.stderr, _stderr.NO_NETNS_PROCESS):
                raise NotFound(
                    f"{self.label}: the process {sandbox.pid} of the namespace does not exist: {res.stderr.strip()}"
                )
        if res.rc == 127:
            why = f"dig is not installed on {self.node.name}: install bind9-dnsutils ({_why(res)})"
            raise CommandFailed(self.label, shlex.join(cmd), replace(res, stderr=why))
        if res.rc not in (0, 9):  # 9: no server replies
            raise CommandFailed(self.label, shlex.join(cmd), res)
        doc = _dig_document(res.stdout, self.label)
        if res.rc == 9:
            return DnsAnswer(name, type, server or "", "timeout", [], None, raw=raw_data(raw, doc))
        return _dig_answer(name, type, server or "", doc, self.label, raw)

    def tc(self, ifname: str, raw: bool = False) -> "TcState | None":
        """The tc qdiscs and filters on one device in this namespace (tc -j -s -d). In the host namespace, tc
        runs as the SSH user: it reads and needs no root. In a pod, it runs under sudo (nsenter).
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The TcState, or None if the device does not exist: the stderr of tc qdisc show has "Cannot
            find device" (a text match).

        Raises:
            InvalidValue: the interface name has a wrong form. Nothing runs.
            TypeError: raw is not a bool, or ifname is not a str. Nothing runs.
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: tc fails for another cause (also tc filter show for a device that is deleted
                after tc qdisc show), or (in a pod) crictl fails.
            JSONError: the output of tc is not JSON or has a wrong form, or (in a pod) the output of crictl
                has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        _values.boolean(raw, "raw")
        argv = ["tc", "-j", "-s", "-d", "qdisc", "show", "dev", _values.ifname(ifname)]
        qdiscs = self.run(argv, timeout=30, check=False)
        if _stderr.says(qdiscs.rc, qdiscs.stderr, _stderr.CANNOT_FIND_DEVICE):
            return None
        if not qdiscs.ok:
            raise CommandFailed(self.label, shlex.join(argv), qdiscs)
        filters: dict[str, list[TcFilter]] = {}
        for direction in TC_DIRECTIONS:
            out = self.run(["tc", "-j", "-s", "-d", "filter", "show", "dev", ifname, direction], timeout=30)
            # tc shows a line for each pref with no options; the filter itself is the line with options.
            filters[direction] = [parse_filter(e, direction, raw) for e in out.json_list() if "options" in e]
        return TcState(self, ifname, [parse_qdisc(q, raw) for q in qdiscs.json_list()], filters)

    def sockets(self, raw: bool = False) -> "list[Socket]":
        """The listening TCP and UDP sockets of the namespace, with their processes. It runs the exact command
        `ss -H -l -n -t -u -p` under sudo: ss needs root to show the processes of other users.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The sockets, in the order of ss. The list is empty if no socket listens.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ss fails, or (in a pod) crictl fails.
            JSONError: a line of ss has a wrong form, or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        out = self.run(["ss", "-H", "-l", "-n", "-t", "-u", "-p"], sudo=True, timeout=30).stdout
        return [_socket(self.label, line, raw) for line in out.splitlines() if line.strip()]

    def routes(self, raw: bool = False) -> "list[Route]":
        """The IPv4 routes of the main table of the namespace, from the exact command
        `ip -j route show table main`. In the host namespace, ip runs as the SSH user.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The routes, in the order of ip. The list is empty if the table has no route.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ip fails, or (in a pod) crictl fails.
            JSONError: the output of ip is not a JSON list of objects, a route has no dst, or (in a pod) the
                output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        found = self.run(["ip", "-j", "route", "show", "table", "main"], timeout=30).json_list()
        return [_route(self.label, r, raw) for r in found]

    def route_rules(self, raw: bool = False) -> "list[RouteRule]":
        """The IPv4 routing policy rules of the namespace, from the exact command `ip -j rule show`. In the
        host namespace, ip runs as the SSH user.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The rules, in the order of their priority. The list is empty if ip shows none.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ip fails, or (in a pod) crictl fails.
            JSONError: the output of ip is not a JSON list of objects, or a rule has no priority, or (in a
                pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        found = self.run(["ip", "-j", "rule", "show"], timeout=30).json_list()
        return [_route_rule(self.label, r, raw) for r in found]

    def fdb(self, ifname: str, raw: bool = False) -> "list[FdbEntry] | None":
        """The forwarding database of one bridge or vxlan interface. Two exact commands run:
        - `ip -j link show dev <ifname>`: it finds out if the device exists.
        - `bridge -j fdb show dev <ifname>`.
        bridge exits with 255 for a missing device. SSH also gives 255 for its own failure. Thus ip checks
        the device first.
        In the host namespace, both run as the SSH user: they read and need no root. bridge is in /usr/sbin:
        the PATH of each node command has it. In a pod, they run under sudo (nsenter).
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The entries, in the order of bridge. The list is empty if the device has no entry. None if
            the device does not exist: ip exits with 1 and its stderr has "does not exist" (a text match).

        Raises:
            InvalidValue: the interface name has a wrong form. Nothing runs.
            TypeError: raw is not a bool, or ifname is not a str. Nothing runs.
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ip fails for another cause, bridge fails, or (in a pod) crictl fails.
            JSONError: the output of bridge is not a JSON list of objects, an entry has no mac, or (in a
                pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node, or bridge exits with 255 (the device is deleted after
                the check of ip).
            WaitTimeout: the command does not end in time."""
        _values.boolean(raw, "raw")
        link = ["ip", "-j", "link", "show", "dev", _values.ifname(ifname)]
        res = self.run(link, timeout=30, check=False)
        if res.rc == 1 and _stderr.says(res.rc, res.stderr, _stderr.NO_IP_DEVICE):
            return None
        if not res.ok:
            raise CommandFailed(self.label, shlex.join(link), res)
        found = self.run(["bridge", "-j", "fdb", "show", "dev", ifname], timeout=30).json_list()
        return [_fdb_entry(self.label, ifname, e, raw) for e in found]

    def neighbors(self, raw: bool = False) -> "list[Neighbor]":
        """The neighbor table of the namespace (ARP and NDP), from the exact command `ip -j neigh show`. In
        the host namespace, ip runs as the SSH user.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The neighbors, in the order of ip. The list is empty if the table is empty.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ip fails, or (in a pod) crictl fails.
            JSONError: the output of ip is not a JSON list of objects, a neighbor has no dst, or (in a pod)
                the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        found = self.run(["ip", "-j", "neigh", "show"], timeout=30).json_list()
        return [_neighbor(self.label, n, raw) for n in found]

    def add_vlan(self, parent: str, vlan_id: int, name: str) -> Handle:
        """Add a VLAN interface on a parent interface. It needs root: it runs the exact command
        `ip link add link <parent> name <name> type vlan id <vlan_id>` under sudo. The new interface is down:
        set_link(name, up=True) brings it up. A name that exists is not replaced: ip fails ("File exists").
        1. Limits.read_only refuses the call first.
        2. The checks of the values: vlan_id is 0 to 4094.
        3. interface(name) reads the interface of the name. If it is a VLAN interface on parent with vlan_id,
           nothing changes.
        4. The change.

        Returns:
            A Handle. Its undo() deletes the interface: `ip link delete dev <name>`. If the VLAN interface was
            there, undo() does nothing. undo() raises NotFound if the interface is gone, and CommandFailed,
            Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: an interface name has a wrong form, or vlan_id is not 0 to 4094. Nothing runs.
            TypeError: parent or name is not a str, or vlan_id is not an int. Nothing runs.
            NotFound: the parent does not exist (ip says "Cannot find device"), or the namespace is of a pod
                that has no ready sandbox now.
            CommandFailed: ip fails for another cause, for example "File exists" (the name exists and is not
                this VLAN interface), or (in a pod) crictl fails.
            JSONError: the output of ip has a wrong form, or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.label, "add_vlan()")
        _values.ifname(parent)
        vlan = _values.number_in(vlan_id, "vlan_id", 0, 4094)
        _values.ifname(name)
        old = self.interface(name, raw=True)
        if old is not None and old.kind == "vlan" and old.vlan_id == vlan and (old.raw or {}).get("link") == parent:
            return Handle()
        _ip_change(self, ["ip", "link", "add", "link", parent, "name", name, "type", "vlan", "id", str(vlan)])
        return Handle(lambda: _ip_change(self, ["ip", "link", "delete", "dev", name]))

    def add_address(self, ifname: str, cidr: str) -> Handle:
        """Add an IP address to an interface. It needs root: it runs the exact command
        `ip addr add <cidr> dev <ifname>` under sudo. The same address with another prefix length makes ip
        fail ("File exists").
        1. Limits.read_only refuses the call first.
        2. The checks of the values: cidr is an IPv4 or an IPv6 address with a prefix length, for example
           "10.0.0.5/24".
        3. interface(ifname) reads the addresses. If the interface has the address with the same prefix
           length, nothing changes.
        4. The change.

        Returns:
            A Handle. Its undo() deletes this address only: `ip addr del <cidr> dev <ifname>`. If the address
            was there, undo() does nothing. undo() raises NotFound if the interface is gone, and CommandFailed
            (also for an address that is gone), Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: the interface name has a wrong form, or cidr is not an address with a prefix length.
                Nothing runs.
            TypeError: ifname or cidr is not a str. Nothing runs.
            NotFound: the interface does not exist (ip says "Cannot find device"), or the namespace is of a
                pod that has no ready sandbox now.
            CommandFailed: ip fails for another cause, for example "File exists", or (in a pod) crictl fails.
            JSONError: the output of ip has a wrong form, or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.label, "add_address()")
        _values.ifname(ifname)
        address = _values.ip_interface(cidr)
        old = self.interface(ifname, raw=True)
        if old is not None and address in _cidrs(old.raw or {}):
            return Handle()
        _ip_change(self, ["ip", "addr", "add", address, "dev", ifname])
        return Handle(lambda: _ip_change(self, ["ip", "addr", "del", address, "dev", ifname]))

    def set_link(self, ifname: str, up: bool) -> Handle:
        """Set the administrative state of an interface. It needs root: it runs the exact command
        `ip link set dev <ifname> up|down` under sudo. It does not wait for the carrier.
        1. Limits.read_only refuses the call first.
        2. The checks of the values.
        3. interface(ifname) reads the old state. If it is the given state, nothing changes.
        4. The change.

        Returns:
            A Handle. Its undo() sets the old state with the same command. If the state did not change, undo()
            does nothing. undo() raises NotFound, CommandFailed, Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            TypeError: ifname is not a str, or up is not a bool. Nothing runs.
            NotFound: the interface does not exist (nothing changes), or the namespace is of a pod that has no
                ready sandbox now.
            CommandFailed: ip fails, or (in a pod) crictl fails.
            JSONError: the output of ip has a wrong form, or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.label, "set_link()")
        _values.ifname(ifname)
        _values.boolean(up, "up")
        old = self.interface(ifname)
        if old is None:
            raise NotFound(f"{self.label}: no interface {ifname}")
        if old.up == up:
            return Handle()
        _ip_change(self, ["ip", "link", "set", "dev", ifname, "up" if up else "down"])
        return Handle(lambda: _ip_change(self, ["ip", "link", "set", "dev", ifname, "up" if old.up else "down"]))

    def add_route(self, destination: str, via: str | None = None, dev: str | None = None) -> Handle:
        """Add an IPv4 route to the main table. It needs root: it runs the exact command
        `ip -4 route add <destination> [via <via>] [dev <dev>]` under sudo. Give via, dev or both. Another
        route to the destination with no metric makes ip fail ("File exists").
        - destination: "default", or an IPv4 prefix with no host bits ("10.0.0.0/24"; "10.0.0.5" is a /32).
        - via: the IPv4 address of the gateway.
        - dev: the interface.
        1. Limits.read_only refuses the call first.
        2. The checks of the values.
        3. routes() reads the main table. If it has the route, nothing changes: a unicast route to the
           destination with no metric, the gateway via (no gateway if via is None) and the interface dev (each
           interface if dev is None).
        4. The change.

        Returns:
            A Handle. Its undo() deletes this route: `ip -4 route del` with the same arguments. If the route was
            there, undo() does nothing. undo() raises NotFound if the interface is gone, and CommandFailed (also
            for a route that is gone), Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: no via and no dev, the destination is not default or an IPv4 prefix, via is not an
                IPv4 address, or dev is not an interface name. Nothing runs.
            TypeError: destination is not a str, or via or dev is not a str or None. Nothing runs.
            NotFound: the interface does not exist (ip says "Cannot find device"), or the namespace is of a
                pod that has no ready sandbox now.
            CommandFailed: ip fails for another cause, for example "File exists" (another route to the
                destination) or "Nexthop has invalid gateway", or (in a pod) crictl fails.
            JSONError: the output of ip has a wrong form, or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.label, "add_route()")
        spec = [_values.ipv4_destination(destination)]
        if via is not None:
            via = _values.ipv4_address(_values.text(via, "via"))
            spec += ["via", via]
        if dev is not None:
            spec += ["dev", _values.ifname(_values.text(dev, "dev"))]
        if via is None and dev is None:
            raise InvalidValue("add_route(): give via, dev or both")
        if any(_is_route(r, spec[0], via, dev) for r in self.routes()):
            return Handle()
        _ip_change(self, ["ip", "-4", "route", "add", *spec])
        return Handle(lambda: _ip_change(self, ["ip", "-4", "route", "del", *spec]))

    def move_link(self, name: str, to: "NetNS", new_name: str | None = None) -> Handle:
        """Move a link to another network namespace of the same node, optionally with a new name. It needs root: it
        runs the exact command `ip link set dev <name> netns <pid> [name <new_name>]` under sudo, in this
        namespace. The pid is a process of the target namespace: 1 for the host namespace, the pid of the sandbox
        of a pod, or the pid of node.netns_of(pid). The kernel sets the link down when it moves it.
        1. Limits.read_only refuses the call first.
        2. The checks of the values: the same node, and a link that is down if new_name is given.
        3. interface(name) reads the old state. For a namespace of a process, `true` runs in it: ip exits with
           255 for a pid that does not exist, and 255 is also the failure of ssh.
        4. The change.

        Returns:
            A Handle. Its undo() moves the link back with the same command, in the target namespace, with its old
            name. The link stays down: set_link() brings it up. undo() raises NotFound, CommandFailed, Unreachable
            or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: a name has a wrong form, or `to` is on another node (nothing runs), or new_name is given
                and the link is up (nothing changes): set_link(name, up=False) first.
            TypeError: name is not a str, new_name is not a str or None, or `to` is not a NetNS. Nothing runs.
            NotFound: the link does not exist (nothing changes), or a namespace is of a pod that has no ready
                sandbox now, or of a process that does not exist.
            CommandFailed: ip fails for another cause, for example "An interface with the same name exists in the
                target netns", or crictl fails.
            JSONError: the output of ip has a wrong form, or the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.label, "move_link()")
        _values.ifname(name)
        _values.instance(to, NetNS, "to")
        if new_name is not None:
            _values.ifname(_values.text(new_name, "new_name"))
        if to.node.name != self.node.name:
            raise InvalidValue(
                f"{self.label}: move_link(): {to.label} is on another node: give a namespace of {self.node.name}"
            )
        old = self.interface(name)
        if old is None:
            raise NotFound(f"{self.label}: no interface {name}")
        if new_name is not None and old.up:
            raise InvalidValue(
                f"{self.label}: {name} is up: set_link({name!r}, up=False) before a move with a new name"
            )
        _move_link(self, name, to, new_name)
        return Handle(lambda: _move_link(to, new_name or name, self, None if new_name is None else name))

    def rename_link(self, name: str, new_name: str) -> Handle:
        """Give a link a new name. It needs root: it runs the exact command `ip link set dev <name> name <new_name>`
        under sudo. The link must be down: set_link(name, up=False) first.
        1. Limits.read_only refuses the call first.
        2. The checks of the values.
        3. interface(name) reads the old state. If new_name is the name, nothing changes.
        4. The change.

        Returns:
            A Handle. Its undo() gives the link its old name with the same command. If new_name is the name, undo()
            does nothing. undo() raises NotFound, CommandFailed, Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: a name has a wrong form (nothing runs), or the link is up (nothing changes).
            TypeError: name or new_name is not a str. Nothing runs.
            NotFound: the link does not exist (nothing changes), or the namespace is of a pod that has no ready
                sandbox now, or of a process that does not exist.
            CommandFailed: ip fails, for example "File exists" (new_name is taken), or (in a pod) crictl fails.
            JSONError: the output of ip has a wrong form, or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.label, "rename_link()")
        _values.ifname(name)
        _values.ifname(_values.text(new_name, "new_name"))
        old = self.interface(name)
        if old is None:
            raise NotFound(f"{self.label}: no interface {name}")
        if new_name == name:
            return Handle()
        if old.up:
            raise InvalidValue(f"{self.label}: {name} is up: set_link({name!r}, up=False) before rename_link()")
        _ip_change(self, ["ip", "link", "set", "dev", name, "name", new_name])
        return Handle(lambda: _ip_change(self, ["ip", "link", "set", "dev", new_name, "name", name]))

    def delete_link(self, name: str, ignore_not_found: bool = False) -> None:
        """Delete a link. It needs root: it runs the exact command `ip link delete dev <name>` under sudo. The kernel
        also deletes the links that depend on it: the peer of a veth, and the VLAN interfaces on it. It returns no
        Handle: an undo cannot make each kind of link again with all its settings. With ignore_not_found=True, a
        link that does not exist is not an error: the call does nothing. A cleanup uses it.
        1. Limits.read_only refuses the call first.
        2. The checks of the values.
        3. The change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: the name has a wrong form. Nothing runs.
            TypeError: name is not a str, or ignore_not_found is not a bool. Nothing runs.
            NotFound: the link does not exist (ip says "Cannot find device"). ignore_not_found=True skips only this
                error. Also: the namespace is of a pod that has no ready sandbox now, or of a process that does not
                exist.
            CommandFailed: ip fails for another cause, for example "Operation not supported" (lo), or (in a pod)
                crictl fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        refuse_write(self.node.limits, self.label, "delete_link()")
        _values.ifname(name)
        _values.boolean(ignore_not_found, "ignore_not_found")
        _ip_change(self, ["ip", "link", "delete", "dev", name], ignore_not_found)

    def set_mtu(self, ifname: str, mtu: int) -> Handle:
        """Set the MTU of an interface. It needs root: it runs the exact command `ip link set dev <ifname> mtu <mtu>`
        under sudo. The driver checks the MTU against its own range.
        1. Limits.read_only refuses the call first.
        2. The checks of the values: mtu is MIN_MTU (68) to MAX_MTU (65535).
        3. interface(ifname) reads the old MTU. If it is the same MTU, nothing changes.
        4. The change.

        Returns:
            A Handle. Its undo() sets the old MTU with the same command. If the MTU did not change, undo() does
            nothing. undo() raises NotFound, CommandFailed, Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: the interface name has a wrong form, or mtu is not 68 to 65535. Nothing runs.
            TypeError: ifname is not a str, or mtu is not an int. Nothing runs.
            NotFound: the interface does not exist (nothing changes), or the namespace is of a pod that has no
                ready sandbox now, or of a process that does not exist.
            CommandFailed: ip fails, for example "Invalid argument" (the driver refuses the MTU), or (in a pod)
                crictl fails.
            JSONError: the output of ip has a wrong form, or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.node.limits, self.label, "set_mtu()")
        _values.ifname(ifname)
        _values.number_in(mtu, "mtu", MIN_MTU, MAX_MTU)
        old = self.interface(ifname)
        if old is None:
            raise NotFound(f"{self.label}: no interface {ifname}")
        if old.mtu == mtu:
            return Handle()
        _ip_change(self, ["ip", "link", "set", "dev", ifname, "mtu", str(mtu)])
        return Handle(lambda: _ip_change(self, ["ip", "link", "set", "dev", ifname, "mtu", str(old.mtu)]))


def _cidrs(link: dict[str, Any]) -> list[str]:
    """Returns the addresses of an object of ip -j addr with their prefix lengths, for example "10.0.0.5/24".
    ip shows each address in its normal form. An address with no prefix length is left out. Raises nothing."""
    return [
        f"{a.get('local')}/{prefix}"
        for a in items(link, "addr_info")
        if a.get("local") and (prefix := _whole_int(a.get("prefixlen"))) is not None
    ]


def _is_route(route: "Route", destination: str, via: str | None, dev: str | None) -> bool:
    """Tell if the route is the route of add_route(destination, via, dev): unicast, no metric, the gateway via
    ("" for None) and the interface dev (each interface for None). destination is in the normal form of
    _values.ipv4_destination: ip shows a /32 prefix with no length, and 0.0.0.0/0 as "default". Returns True
    or False. Raises nothing."""
    matches = (destination, destination.removesuffix("/32")) + (("default",) if destination == "0.0.0.0/0" else ())
    return (
        route.destination in matches
        and route.type == ""
        and not route.metric
        and route.gateway == (via or "")
        and (dev is None or route.device == dev)
    )


def _move_link(source: NetNS, name: str, to: NetNS, new_name: str | None) -> None:
    """Move the link `name` of source to the namespace `to`, with new_name if it is not None: the exact command
    `ip link set dev <name> netns <pid> [name <new_name>]` in source. For a namespace of a process, `true` runs in
    it first: ip exits with 255 for a pid that does not exist, and 255 is also the failure of ssh. Returns
    nothing. Raises NotFound if a namespace or the link does not exist, CommandFailed if ip fails for another
    cause, and each error of NetNS.run."""
    if to.pid is not None:
        to.run(["true"])
    argv = ["ip", "link", "set", "dev", name, "netns", str(_netns_pid(to))]
    _ip_change(source, argv if new_name is None else [*argv, "name", new_name])


def _ip_change(netns: NetNS, argv: list[str], ignore_not_found: bool = False) -> None:
    """Run an ip command that changes the namespace, under sudo. Returns nothing. Raises NotFound if ip
    cannot find the interface ("Cannot find device"), unless ignore_not_found is True: then the call does
    nothing. Raises CommandFailed if ip fails for another cause, and each error of NetNS.run."""
    log.info("%s: %s", netns.label, shlex.join(argv))
    res = netns.run(argv, sudo=True, timeout=30, check=False)
    if _stderr.says(res.rc, res.stderr, _stderr.CANNOT_FIND_DEVICE) and ignore_not_found:
        return
    if _stderr.says(res.rc, res.stderr, _stderr.CANNOT_FIND_DEVICE):
        raise NotFound(f"{netns.label}: {shlex.join(argv)}: {res.stderr.strip()}")
    if not res.ok:
        raise CommandFailed(netns.label, shlex.join(argv), res)


@dataclass(frozen=True)
class SocketProcess:
    """A process that has a socket open."""

    name: str  # the command name, as ss shows it
    pid: int


@dataclass(frozen=True)
class Socket:
    """A listening TCP or UDP socket, from ss -H -l -n -t -u -p."""

    protocol: str  # "tcp" or "udp"
    state: str  # "LISTEN" for TCP, "UNCONN" for UDP
    address: str  # the local address without brackets: "0.0.0.0", "::", "127.0.0.1", "*" (each address)
    device: str  # the interface after "%" in the address ("127.0.0.53%lo"); "" if none
    port: int | None  # the local port; None if ss shows "*"
    processes: list[SocketProcess]  # empty if no process has the socket (a socket of the kernel, for example vxlan)
    raw: str | None = field(default=None, compare=False, repr=False)  # the line of ss


@dataclass(frozen=True)
class NextHop:
    """One next hop of a multipath (ECMP) route. A field that ip does not show has its empty value."""

    gateway: str  # "" if the next hop has no gateway
    device: str  # the interface
    weight: int | None  # the share of the traffic, for example 1
    flags: list[str]  # for example ["onlink"]


@dataclass(frozen=True)
class Route:
    """A route of the main table, from ip -j route show table main. A field that ip does not show has its
    empty value. A multipath (ECMP) route has its next hops in nexthops, and no gateway and no device."""

    destination: str  # "default" or a prefix, for example "10.244.1.0/24"
    gateway: str  # "" if the route has no gateway, or if it is a multipath route (see nexthops)
    device: str  # the interface; "" for a route with no interface (type "blackhole"), or a multipath route
    protocol: str  # "kernel", "dhcp", "static", "bird", ...
    scope: str  # "link" or "host"; "" for the scope global
    source: str  # the preferred source address (prefsrc)
    metric: int | None
    type: str  # "" for unicast; "blackhole", "unreachable", "local", ...
    flags: list[str]  # for example ["onlink"]
    nexthops: list[NextHop]  # the next hops of a multipath route; [] for a route with one next hop
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the object of ip -j route


@dataclass(frozen=True)
class RouteRule:
    """A routing policy rule, from ip -j rule show. A field that ip does not show has its empty value."""

    priority: int
    source: str  # "all", or a prefix of source addresses
    destination: str  # "" (each destination), or a prefix
    iif: str  # the input interface; "" if the rule has none
    oif: str  # the output interface; "" if the rule has none
    fwmark: str  # the firewall mark, with "/mask" if the rule has a mask; "" if none
    table: str  # the table to look up: "local", "main", "default" or a number; "" for another action
    action: str  # "" for a table lookup; "unreachable", "prohibit", "blackhole", "goto", ...
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the object of ip -j rule


@dataclass(frozen=True)
class FdbEntry:
    """An entry of the forwarding database of a bridge or a vxlan interface, from bridge -j fdb show. A
    field that bridge does not show has its empty value."""

    mac: str
    device: str  # the interface of the entry
    destination: str  # the remote tunnel address of a vxlan entry; "" if none
    vlan: int | None
    master: str  # the bridge of the device; "" if none
    state: str  # "permanent", "static", "stale", ...; "" for a learned entry
    flags: list[str]  # for example ["self"] or ["master"]
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the object of bridge -j


@dataclass(frozen=True)
class Neighbor:
    """An entry of the neighbor table (ARP for IPv4, NDP for IPv6), from ip -j neigh show."""

    address: str  # the IP address of the neighbor
    device: str  # the interface
    mac: str  # the link-layer address; "" if the kernel does not know it (INCOMPLETE, FAILED)
    states: list[str]  # for example ["REACHABLE"], ["STALE"], ["PERMANENT"]
    router: bool
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the object of ip -j neigh


@dataclass(frozen=True)
class Target:
    """The destination of a probe: an address, and the namespace that has it, if known."""

    netns: NetNS | None  # None: a plain address, nothing observed at the far end
    address: str  # the IP address; "" until run() reads the address of the namespace
    ifname: str | None = None  # the interface of the namespace that has the address (at()); None: the first


def _target(destination: "NetNS | Target | str") -> Target:
    """Returns the destination as a Target: a Target as it is, a str as an IP address, a NetNS with no
    address yet. Raises InvalidValue if a str is not an IP address, and TypeError if the destination is not
    a NetNS, a Target or a str."""
    if isinstance(destination, Target):
        return destination
    if isinstance(destination, NetNS):
        return Target(destination, "")
    if not isinstance(destination, str):
        raise TypeError(f"the destination must be a NetNS, a Target or a str, not {type(destination).__name__}")
    return Target(None, _values.ip_address(destination))


def _resolved(target: Target) -> Target:
    """Returns the target with its address: the target as it is if it has an address or no namespace.
    Raises NotFound if its namespace has no IPv4 address there, and each error of NetNS.address_of."""
    if target.address or target.netns is None:
        return target
    address = target.netns.address_of(target.ifname)
    if address is None:
        raise NotFound(f"{target.netns.label}: no IPv4 address on {target.ifname or 'any interface'}")
    return Target(target.netns, address, target.ifname)


class Probe:
    """An ICMP probe that the caller builds: from a namespace to a target, optionally through one
    interface, with a count. run() sends it. The other methods send nothing."""

    def __init__(self, source: NetNS, target: Target) -> None:
        """A probe from source to target with 3 echo requests. It sends nothing. Raises nothing."""
        self.source = source
        self.target = target
        self._via: str | None = None
        self._count = 3

    def via(self, ifname: str) -> "Probe":
        """Send through this interface of the source (ping -I).

        Returns:
            The same Probe.

        Raises:
            InvalidValue: the interface name has a wrong form. Nothing runs.
            TypeError: ifname is not a str. Nothing runs."""
        self._via = _values.ifname(ifname)
        return self

    def count(self, n: int) -> "Probe":
        """Set the number of echo requests (default 3).

        Returns:
            The same Probe.

        Raises:
            InvalidValue: n is less than 1.
            TypeError: n is not an int."""
        if _values.integer(n, "n") < 1:
            raise InvalidValue(f"count {n}: give 1 or more")
        self._count = n
        return self

    def describe(self) -> str:
        """The probe in words, for check names: "source -> destination (address) via interface". Before
        run(), the address of a namespace target is not known yet: the text shows the interface.

        Returns:
            The text.

        Raises:
            Nothing."""
        address = self.target.address or self.target.ifname or "first IPv4 address"
        text = f"{self.source.label} -> {address}"
        if self.target.netns is not None:
            text = f"{self.source.label} -> {self.target.netns.label} ({address})"
        if self._via:
            text += f" via {self._via}"
        return text

    def _ping(self, size: int | None) -> tuple[str, int, int, float | None, float | None, list[str]]:
        """Send the pings under sudo. Returns (output, sent, received, rtt_avg, rtt_max, errors).
        A ping that fails with no summary (for example "Network is unreachable", or sudo needs a password)
        goes into errors.

        Raises:
            CommandFailed: ping is not installed (exit code 127), or (in a pod) crictl fails.
            JSONError: ping exits with 0 and its output has no summary, or (in a pod) the output of crictl
                has a wrong form.
            NotFound: the namespace is of a pod that has no ready sandbox now.
            Unreachable: SSH does not reach the node.
            WaitTimeout: ping does not end in time."""
        argv = ["ping", "-n", "-c", str(self._count), "-i", "0.2", "-W", str(REPLY_WAIT)]
        if self._via:
            argv += ["-I", self._via]
        if size:
            header = 48 if ipaddress.ip_address(self.target.address).version == 6 else 28
            argv += ["-M", "do", "-s", str(size - header)]  # 40+8 bytes IPv6/ICMPv6, or 20+8 bytes IPv4/ICMP
        argv.append(self.target.address)
        res = self.source.run(argv, timeout=self._count + REPLY_WAIT + 30, check=False, sudo=True)
        if res.rc == 127:
            raise CommandFailed(self.source.label, shlex.join(argv), res)
        output = res.stdout + res.stderr
        counts = _parse_ping(output)
        if counts is None and res.ok:
            raise JSONError(f"{self.source.label}: {shlex.join(argv)}: the output has no summary: {output[:200]!r}")
        if counts is None:
            return output, 0, 0, None, None, [f"ping on {self.source.node.name}: {_why(res)}"]
        sent, received, rtt_avg, rtt_max = counts
        return output, sent, received, rtt_avg, rtt_max, []

    def run(self) -> "ProbeResult":
        """Send the probe: ip route get, then ping. If the target is a namespace, tcpdump there records the
        interface that each echo request arrives on. ip, ping and tcpdump run under sudo.

        Returns:
            The ProbeResult. It is a measurement: a probe with no replies is a result, not an exception.
            A failed ip route get, ping or tcpdump (a command that ends with an exit code that is not 0 and
            not 127) is in result.errors, not an exception. A ping that fails and gives no summary has
            sent 0.

        Raises:
            NotFound: the target namespace has no IPv4 address (on the interface of at()), or the source
                or the target namespace is of a pod that has no ready sandbox now.
            CommandFailed: ip or ping is not installed (exit code 127), ip fails when it reads the address
                of the target namespace, or (in a pod) crictl fails.
            JSONError: the output of ip is not JSON, ping exits with 0 and gives no summary, or (in a pod)
                the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node of the source or of the target.
            WaitTimeout: a command does not end in time.
            Error: the tcpdump thread on the target stops with an exception that is not an Error. The
                exception is the cause. An Error of the thread (one of the classes above) is raised as
                it is, after the ping."""
        self.target = _resolved(self.target)
        errors: list[str] = []
        route_cmd = ["ip", "-j", "route", "get", self.target.address]
        if self._via:
            route_cmd += ["oif", self._via]
        route = self.source.run(route_cmd, timeout=30, check=False, sudo=True)
        if route.rc == 127:
            raise CommandFailed(self.source.label, shlex.join(route_cmd), route)
        routes = route.json_list() if route.ok else []
        if not route.ok:
            errors.append(f"ip route get on {self.source.node.name}: {_why(route)}")
        out_interface = str(routes[0].get("dev") or "") if routes else ""
        source_address = str(routes[0].get("prefsrc") or "") if routes else ""
        watcher = None
        arrivals: list[Arrival] = []
        watch_errors: list[str] = []
        failures: list[Exception] = []
        if self.target.netns is not None:
            watcher = threading.Thread(target=_watch, args=(self, arrivals, watch_errors, failures), daemon=True)
            watcher.start()
            time.sleep(1)  # let tcpdump start before the first packet
        try:
            output, sent, received, rtt_avg, rtt_max, ping_errors = self._ping(None)
        except Exception:
            _join(watcher)
            raise
        _join(watcher)
        if failures:
            failure = failures[0]
            if isinstance(failure, Error):
                raise failure
            raise Error(f"{self.describe()}: tcpdump on the target fails: {failure!r}") from failure
        return ProbeResult(
            probe=self,
            sent=sent,
            received=received,
            rtt_avg=rtt_avg,
            rtt_max=rtt_max,
            out_interface=out_interface,
            source_address=source_address,
            arrivals=arrivals,
            output=output,
            errors=errors + watch_errors + ping_errors,
        )


def _join(thread: threading.Thread | None) -> None:
    """Wait for `thread` in short steps so KeyboardInterrupt reaches the main thread. Returns nothing.
    Raises nothing."""
    if thread is None:
        return
    while thread.is_alive():
        thread.join(0.05)


def _watch(probe: Probe, arrivals: list["Arrival"], errors: list[str], failures: list[Exception]) -> None:
    """Run _watch_arrivals() in the thread of Probe.run(). Keep its exception in failures: Probe.run()
    raises it after the join. Raises nothing."""
    try:
        _watch_arrivals(probe, arrivals, errors)
    except Exception as e:  # noqa: BLE001  # Probe.run() raises it again
        failures.append(e)


def _watch_arrivals(probe: Probe, arrivals: list["Arrival"], errors: list[str]) -> None:
    """Run tcpdump on each interface of the target namespace that is up, under sudo, and add each
    echo request seen to arrivals. A failed tcpdump goes into errors. Nothing happens for a
    target with no namespace. It runs in a thread of Probe.run(). Raises each error of NetNS.run
    (NotFound, CommandFailed, JSONError, Unreachable, WaitTimeout): _watch keeps it, and Probe.run()
    raises it again."""
    target = probe.target
    if target.netns is None:
        return
    # The ping sends one packet each 0.2 s and waits REPLY_WAIT for the last reply. An interface that
    # sees no packet listens until the end, so this time sets the duration of the probe.
    count = probe._count  # noqa: SLF001  # one unit with Probe
    listen = REPLY_WAIT + 1 + math.ceil(count * 0.2)
    # One tcpdump on each interface that is up. Thus each line has its interface with each version
    # of tcpdump (only tcpdump 4.99 and later writes the interface with -i any).
    packets = f"icmp[icmptype] = icmp-echo and dst host {target.address}"
    argv = ["sh", "-c", TCPDUMP_EACH, "sh", str(listen), str(count), packets]
    out = target.netns.run(argv, timeout=listen + 30, check=False, sudo=True)
    if not out.ok:
        errors.append(f"tcpdump on {target.netns.node.name}: {_why(out)}")
    for line in out.stdout.splitlines():
        # eth0 16:50:01.123456 IP 10.244.1.2 > 10.244.0.5: ICMP echo request, ...
        if found := re.match(r"(\S+) \S+ IP (\S+) > ", line):
            arrivals.append(Arrival(found.group(1), found.group(2)))
        elif not re.match(r"\S+ (\s*$|tcpdump: verbose|listening on|\d+ packets? )", line):
            errors.append(f"tcpdump on {target.netns.node.name}: {line}")


def _why(result: "Result") -> str:
    """Returns the cause of a failed command: its stderr, or its exit code. Raises nothing."""
    return result.stderr.strip() or f"exit code {result.rc}"


def _parse_ping(output: str) -> tuple[int, int, float | None, float | None] | None:
    """Returns the sent and received counts, and the average and the largest round trip in ms, from the
    summary of ping. A time is None if ping shows no round trip (no reply). Returns None if the output has no
    summary ("N packets transmitted, M received"). Raises nothing."""
    counts = re.search(r"(\d+) packets transmitted, (\d+) received", output)
    if counts is None:
        return None
    sent, received = int(counts.group(1)), int(counts.group(2))
    rtt = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)/", output)
    if rtt is None:
        return sent, received, None, None
    try:
        return sent, received, float(rtt.group(2)), float(rtt.group(3))
    except ValueError:
        return None


@dataclass(frozen=True)
class Arrival:
    """One echo request that tcpdump saw at the target."""

    interface: str  # the interface of the target namespace where the request arrived
    source_address: str  # the source address of the request


@dataclass(frozen=True)
class DnsAnswer:
    """The answer to one DNS query of NetNS.dns()."""

    name: str  # the name of the query
    type: str  # "A", "AAAA", "SRV" or "PTR"
    server: str  # the address of the server; "" if dig used /etc/resolv.conf of the node and no server replied
    rcode: str  # the status of the reply: "NOERROR", "NXDOMAIN", "SERVFAIL", ...; "timeout" if no server replied
    answers: list[str]  # the data of each answer record of the type: "10.96.0.1", "0 100 443 kubernetes.default."
    time_ms: float | None  # the time from the query to the reply; None if no server replied
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the last YAML document of dig


@dataclass(frozen=True)
class ProbeResult:
    """What a probe saw: the replies and the round trips at the source, and the route that it took out.
    If the target is a namespace, it also has the interfaces where the echo requests arrived."""

    probe: Probe
    sent: int = 0
    received: int = 0
    rtt_avg: float | None = None  # ms
    rtt_max: float | None = None  # ms
    out_interface: str = ""  # the interface of the route from the source (ip route get); "" if unknown
    source_address: str = ""  # the source address of the route (ip route get); "" if unknown
    arrivals: list[Arrival] = field(default_factory=list)  # the echo requests that tcpdump saw at the target
    output: str = ""  # the output of ping: stdout, then stderr
    errors: list[str] = field(default_factory=list)  # why a part of the probe saw nothing

    def _evidence(self) -> dict[str, Any]:
        """Returns the evidence of the expectations: the probe, the counts, the route, the arrivals, the
        last lines of ping and the errors. Raises nothing."""
        evidence: dict[str, Any] = {
            "probe": self.probe.describe(),
            "sent": self.sent,
            "received": self.received,
            "rtt_avg_ms": self.rtt_avg,
            "out_interface": self.out_interface,
            "source_address": self.source_address,
            "arrived_on": [a.interface for a in self.arrivals],
            "ping": [*self.output.strip().splitlines()[-3:]],
        }
        if self.errors:
            evidence["errors"] = list(self.errors)
        return evidence

    def expect_reachable(self) -> Expectation:
        """Judge: at least one echo came back.

        Returns:
            The Expectation.

        Raises:
            Nothing."""
        return _expect(
            f"reachable: {self.probe.describe()}", self.received > 0, self.probe.source.node.name, self._evidence()
        )

    def expect_unreachable(self) -> Expectation:
        """Judge: ping sent at least one echo request and no reply came back (for paths that must stay
        isolated, for example across VLANs).

        Returns:
            The Expectation.

        Raises:
            Nothing."""
        return _expect(
            f"not reachable: {self.probe.describe()}",
            self.sent > 0 and self.received == 0,
            self.probe.source.node.name,
            self._evidence(),
        )

    def expect_loss(self, below: float) -> Expectation:
        """Judge: ping lost less than `below` percent of the echo requests. If ping sent no echo request,
        the loss is 100 percent.

        Returns:
            The Expectation.

        Raises:
            TypeError: below is not a number.
            InvalidValue: below is not more than 0 and at most 100."""
        if not 0 < _values.real_number(below, "below") <= 100:
            raise InvalidValue(f"below {below}: give a percent more than 0 and at most 100")
        loss = 100.0
        if self.sent:
            loss = 100.0 * (self.sent - self.received) / self.sent
        return _expect(
            f"loss under {below:g}%: {self.probe.describe()}",
            loss < below,
            self.probe.source.node.name,
            {**self._evidence(), "loss_percent": loss},
        )

    def expect_latency(self, max_below_ms: float) -> Expectation:
        """Judge: at least one echo came back, and the slowest reply took less than `max_below_ms`
        milliseconds. A lost echo does not count.

        Returns:
            The Expectation.

        Raises:
            TypeError: max_below_ms is not a number.
            InvalidValue: max_below_ms is not more than 0."""
        if not _values.real_number(max_below_ms, "max_below_ms") > 0:
            raise InvalidValue(f"max_below_ms {max_below_ms}: give more than 0")
        ok = self.rtt_max is not None and self.rtt_max < max_below_ms
        name = f"latency under {max_below_ms:g} ms: {self.probe.describe()}"
        return _expect(name, ok, self.probe.source.node.name, self._evidence())

    def expect_path(
        self, out: str | None = None, source: str | None = None, arrives_on: str | None = None
    ) -> Expectation:
        """Judge the path of the probe. `out` is the interface that the probe leaves through. `source` is its
        source address. Both come from the route of the source. `arrives_on` is the interface at the far
        end where tcpdump sees the echo requests. expect_path skips a value of None.

        Returns:
            The Expectation.

        Raises:
            InvalidValue: out, source or arrives_on is "".
            TypeError: out, source or arrives_on is not a str or None."""
        for value, what in ((out, "out"), (source, "source"), (arrives_on, "arrives_on")):
            _values.optional_filter(value, what)
        problems = []
        if out is not None and self.out_interface != out:
            problems.append(f"left through {self.out_interface or '?'}, not {out}")
        if source is not None and self.source_address != source:
            problems.append(f"source address {self.source_address or '?'}, not {source}")
        if arrives_on is not None:
            seen = sorted({a.interface for a in self.arrivals})
            if arrives_on not in seen:
                problems.append(f"arrived on {seen or 'nothing'}, not {arrives_on}")
                problems += self.errors  # for example: tcpdump is not installed
        evidence = {"problems": problems, **self._evidence()}  # first: the log line shows the start
        return _expect(f"path: {self.probe.describe()}", not problems, self.probe.source.node.name, evidence)

    def expect_mtu(self, mtu: int) -> Expectation:
        """Judge: the path carries packets of exactly `mtu` bytes with Don't Fragment set, and nothing larger.
        It sends two more pings: one of `mtu` bytes and one of `mtu` + 1 bytes.

        Returns:
            The Expectation. It is a measurement: no reply is a result, not an exception.

        Raises:
            TypeError: mtu is not an int. Nothing runs.
            InvalidValue: mtu is less than MIN_MTU (68, the least MTU of IPv4) or more than MAX_MTU (65535).
                Nothing runs.
            NotFound: the source namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ping is not installed (exit code 127), or (in a pod) crictl fails.
            JSONError: ping exits with 0 and gives no summary, or (in a pod) the output of crictl has a wrong
                form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: ping does not end in time."""
        if not MIN_MTU <= _values.integer(mtu, "mtu") <= MAX_MTU:
            raise InvalidValue(f"mtu {mtu}: give {MIN_MTU} to {MAX_MTU}")
        fits = self._resend(mtu)
        too_big = self._resend(mtu + 1)
        ok = fits.received > 0 and too_big.received == 0
        evidence = {
            "probe": self.probe.describe(),
            f"{mtu} bytes received": fits.received,
            f"{mtu + 1} bytes received": too_big.received,
        }
        return _expect(f"path MTU {mtu}: {self.probe.describe()}", ok, self.probe.source.node.name, evidence)

    def _resend(self, size: int) -> "ProbeResult":
        """Returns a new ProbeResult with the counts of a ping of `size` bytes with Don't Fragment set.
        Raises each error of Probe._ping."""
        output, sent, received, rtt_avg, rtt_max, errors = self.probe._ping(size)  # noqa: SLF001  # one unit with Probe
        return ProbeResult(
            probe=self.probe,
            sent=sent,
            received=received,
            rtt_avg=rtt_avg,
            rtt_max=rtt_max,
            output=output,
            errors=errors,
        )


def _matches(actual: Any, wanted: Any) -> bool:
    """Returns True if each key of `wanted` is in `actual` with a matching value (recursively). Other keys
    are ignored. Raises nothing."""
    if isinstance(wanted, Mapping):
        if not isinstance(actual, dict):
            return False
        return all(key in actual and _matches(actual[key], value) for key, value in wanted.items())
    return bool(actual == plain(wanted))


def _whole_int(value: Any) -> int | None:
    """Returns value if it is an int and not a bool, else None. Raises nothing."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_int(text: str) -> int | None:
    """Returns text as an int if it is an ASCII integer, else None. Raises nothing."""
    if not text.isascii():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _str_list(value: Any) -> list[str]:
    """Returns [str(x) for x in value] if value is a list, else []. Raises nothing."""
    return [str(x) for x in value] if isinstance(value, list) else []


def _interface(link: dict[str, Any], netns: NetNS, raw: bool = False) -> "Interface":
    """Returns the Interface of one object of ip -j -d addr (.raw: the object with raw=True). Raises
    JSONError if the object has no name or no mtu, or the mtu is not a whole number."""
    kind = str(dig(link, "linkinfo", "info_kind", default=""))
    vlan_id = dig(link, "linkinfo", "info_data", "id") if kind == "vlan" else None
    name = link.get("ifname")
    if not name:
        raise JSONError(f"{netns.label}: ip -j -d addr gives an interface with no name")
    return Interface(
        name=str(name),
        kind=kind,
        vlan_id=_whole_int(vlan_id),
        mtu=_required_int(link, "mtu", f"{netns.label}: ip -j -d addr {name}"),
        up="UP" in _str_list(link.get("flags")),
        addresses=[
            str(a.get("local")) for a in items(link, "addr_info") if a.get("scope") != "host" and a.get("local")
        ],
        mac=str(link.get("address") or ""),
        vxlan=_vxlan(dig(link, "linkinfo", "info_data", default={})) if kind == "vxlan" else None,
        raw=raw_data(raw, link),
        netns=netns,
    )


def _required_int(obj: dict[str, Any], key: str, what: str) -> int:
    """Returns the whole number at key of an object that ip always shows. Raises JSONError if it is missing
    or is not a whole number."""
    if obj.get(key) is None:
        raise JSONError(f"{what}: the output has no {key}")
    return field_int(obj.get(key), what, key)


def _required_text(obj: dict[str, Any], key: str, what: str) -> str:
    """Returns the text at key of an object that ip or bridge always shows. Raises JSONError if it is
    missing or is not a str that is not empty."""
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise JSONError(f"{what}: the output has no {key}: {str(obj)[:200]}")
    return value


def _vxlan(data: Any) -> Vxlan:
    """Returns the Vxlan of the info_data of a vxlan interface in ip -j -d. A field that is missing or of
    another type has its empty value. Raises nothing."""
    data = data if isinstance(data, dict) else {}
    vni = data.get("id")
    port = data.get("port")
    return Vxlan(
        id=_whole_int(vni),
        port=_whole_int(port),
        local=str(data.get("local") or ""),
        remote=str(data.get("remote") or data.get("group") or ""),
        device=str(data.get("link") or ""),
        learning=data.get("learning") is True,
        udp_csum=data.get("udp_csum") is True,
    )


def _offloaded(options: dict[str, Any]) -> bool:
    """Returns True if the filter is in hardware: in_hw is set, and in_hw_count is above 0 where the
    kernel shows it. Raises nothing."""
    if options.get("not_in_hw") or not options.get("in_hw"):
        return False
    count = options.get("in_hw_count", 1)
    return not isinstance(count, int) or count > 0


def parse_qdisc(obj: dict[str, Any], raw: bool = False) -> "Qdisc":
    """Read one qdisc of tc -j -s -d qdisc show.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The Qdisc. A field that tc does not show has its empty value.

    Raises:
        JSONError: options is not an object, or a count is not a whole number.
        TypeError: raw is not a bool. Nothing runs."""
    _values.boolean(raw, "raw")
    what = "tc qdisc"
    return Qdisc(
        kind=str(obj.get("kind") or ""),
        handle=str(obj.get("handle") or ""),
        parent="root" if obj.get("root") else str(obj.get("parent") or ""),
        options=dict(field_dict(obj, what, "options")),
        bytes=field_int(obj.get("bytes"), what, "bytes"),
        packets=field_int(obj.get("packets"), what, "packets"),
        drops=field_int(obj.get("drops"), what, "drops"),
        overlimits=field_int(obj.get("overlimits"), what, "overlimits"),
        backlog=field_int(obj.get("backlog"), what, "backlog"),
        raw=raw_data(raw, obj),
    )


def parse_filter(obj: dict[str, Any], direction: str, raw: bool = False) -> "TcFilter":
    """Read one filter of tc -j -s -d filter show. Its actions are in options.actions.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The TcFilter. A field that tc does not show has its empty value.

    Raises:
        JSONError: options is not an object, or a count is not a whole number.
        TypeError: raw is not a bool. Nothing runs."""
    _values.boolean(raw, "raw")
    what = "tc filter"
    options = dict(field_dict(obj, what, "options"))
    handle = options.get("handle")
    return TcFilter(
        direction=direction,
        kind=str(obj.get("kind") or ""),
        protocol=str(obj.get("protocol") or ""),
        pref=field_int(obj.get("pref"), what, "pref"),
        chain=field_int(obj.get("chain"), what, "chain"),
        handle=_whole_int(handle),
        in_hw=_offloaded(options),
        options=options,
        actions=[
            TcAction(
                kind=str(a.get("kind") or ""),
                bytes=field_int(dig(a, "stats", "bytes"), what, "stats.bytes"),
                packets=field_int(dig(a, "stats", "packets"), what, "stats.packets"),
                drops=field_int(dig(a, "stats", "drops"), what, "stats.drops"),
                raw=raw_data(raw, a),
            )
            for a in items(options, "actions")
        ],
        raw=raw_data(raw, obj),
    )


@dataclass(frozen=True)
class Qdisc:
    """A tc qdisc of a device (tc -j -s -d qdisc show). A field that this version of tc does not show
    has its empty value."""

    kind: str  # for example "clsact", "netem", "fq_codel", "noqueue"
    handle: str  # for example "ffff:"
    parent: str  # "root" for the root qdisc
    options: dict[str, Any]  # the settings of the kind, for example the delay of netem
    bytes: int
    packets: int
    drops: int
    overlimits: int
    backlog: int
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the JSON object of tc


@dataclass(frozen=True)
class TcAction:
    """One action of a tc filter, with its counters."""

    kind: str  # for example "gact", "mirred", "police"
    bytes: int
    packets: int
    drops: int
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the JSON object of tc


@dataclass(frozen=True)
class TcFilter:
    """A tc filter of a device (tc -j -s -d filter show). A field that this version of tc does not show
    has its empty value."""

    direction: str  # "ingress" or "egress"
    kind: str  # for example "flower", "u32", "bpf"
    protocol: str
    pref: int
    chain: int
    handle: int | None
    in_hw: bool  # in hardware: in_hw is set, and in_hw_count is above 0 where the kernel shows it
    options: dict[str, Any]  # the options of the kind, for example {"keys": {"ip_proto": "icmp"}}
    actions: list[TcAction]
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the JSON object of tc


TC_DIRECTIONS = ("ingress", "egress")


def _filter_fields(f: TcFilter) -> dict[str, Any]:
    """Returns the fields of a filter for the evidence of a check: the options hold the actions. Raises
    nothing."""
    return {
        "kind": f.kind,
        "protocol": f.protocol,
        "pref": f.pref,
        "chain": f.chain,
        "handle": f.handle,
        "in_hw": f.in_hw,
        "options": f.options,
    }


@dataclass(frozen=True)
class TcState:
    """The tc qdiscs and filters on one device, as tc showed them. expect_* judges them and returns an
    Expectation. packets() adds the packet counters of the matching filters."""

    netns: NetNS
    dev: str
    qdiscs: list[Qdisc]
    filters: dict[str, list[TcFilter]]  # "ingress" / "egress" -> the filters

    def find(self, direction: str, kind: str | None = None, match: Mapping[str, Any] | None = None) -> list[TcFilter]:
        """The filters in `direction` ("ingress" or "egress") of this kind whose options contain `match`
        (for example {"keys": {"ip_proto": "icmp"}}).

        Returns:
            The filters. The list is empty if none matches.

        Raises:
            InvalidValue: direction is not "ingress" or "egress", or kind is "".
            TypeError: direction is not a str, kind is not a str or None, or match is not a mapping or None."""
        _values.one_of(direction, TC_DIRECTIONS, "tc direction")
        _values.optional_filter(kind, "kind")
        if match is not None:
            _values.mapping(match, "match")
        found: list[TcFilter] = []
        for f in self.filters.get(direction, []):
            if kind is not None and f.kind != kind:
                continue
            if match is not None and not _matches(f.options, match):
                continue
            found.append(f)
        return found

    def expect_qdisc(self, kind: str) -> Expectation:
        """Judge: the device has a qdisc of this kind.

        Returns:
            The Expectation.

        Raises:
            TypeError: kind is not a str."""
        _values.text(kind, "kind")
        kinds = [q.kind for q in self.qdiscs]
        return _expect(
            f"tc qdisc {kind} on {self.netns.label} {self.dev}", kind in kinds, self.netns.node.name, {"qdiscs": kinds}
        )

    def expect_filter(
        self, direction: str, kind: str, match: Mapping[str, Any] | None = None, offloaded: bool | None = None
    ) -> Expectation:
        """Judge: a filter of this kind in `direction` whose options contain `match`. With offloaded=True it
        must be in hardware (in_hw). With offloaded=False it must not be.

        Returns:
            The Expectation.

        Raises:
            InvalidValue: direction is not "ingress" or "egress".
            TypeError: kind is not a str, match is not a mapping or None, or offloaded is not a bool. Nothing
                runs."""
        _values.text(kind, "kind")
        if offloaded is not None:
            _values.boolean(offloaded, "offloaded")
        found = self.find(direction, kind, match)
        if offloaded is not None:
            found = [f for f in found if f.in_hw == offloaded]
        name = f"tc {direction} {kind} filter on {self.netns.label} {self.dev}"
        if match is not None:
            name += f" matching {json.dumps(plain(match), separators=(',', ':'))}"
        if offloaded is True:
            name += ", in hardware"
        if offloaded is False:
            name += ", in software"
        filters = [_filter_fields(f) for f in self.filters.get(direction, [])]
        return _expect(name, found, self.netns.node.name, {"filters": filters})

    def packets(self, direction: str, kind: str | None = None, match: Mapping[str, Any] | None = None) -> int:
        """The packets that the actions of the matching filters have seen. Read tc again for a newer count.

        Returns:
            The number of packets.

        Raises:
            InvalidValue: direction is not "ingress" or "egress", or kind is "".
            TypeError: kind is not a str or None, or match is not a mapping or None."""
        return sum(a.packets for f in self.find(direction, kind, match) for a in f.actions)


def _is_host(netns: NetNS) -> bool:
    """Tell if the namespace is the host namespace of its node: it has no pod and no process. Returns True if
    it is, else False. Raises nothing."""
    return netns.pod is None and netns.pid is None


def _netns_pid(netns: NetNS) -> int:
    """Returns the pid of a process in the namespace: 1 for the host namespace, the pid of the ready sandbox of
    a pod (crictl runs under sudo on each call), or the pid of netns_of().

    Raises NotFound if the pod has no ready sandbox (for example the pod is deleted), or if the runtime
    gives no pid. Raises CommandFailed if crictl fails, JSONError if its output has a wrong form, and
    Unreachable or WaitTimeout from SSH."""
    if netns.pid is not None:
        return netns.pid
    if netns.pod is None:
        return 1
    return _ready_sandbox(netns.node, netns.pod).pid or 0


def _ready_sandbox(node: "Node", pod: "Pod", raw: bool = False) -> "Inspect":
    """Returns the crictl inspectp of the ready sandbox of the pod, with a pid (.raw with raw=True). crictl
    runs under sudo.

    Raises NotFound if the pod has no ready sandbox (for example the pod is deleted), or if the runtime
    gives no pid. Raises CommandFailed if crictl fails, JSONError if its output has a wrong form, and
    Unreachable or WaitTimeout from SSH."""
    sandbox = node.cri.sandbox(pod)
    if sandbox is None or sandbox.state != "ready":
        raise NotFound(f"pod {pod.label}: no ready sandbox on {node.name}")
    found = node.cri.inspect(sandbox, raw=raw)
    if found is None or found.pid is None:
        raise NotFound(f"pod {pod.label}: crictl inspectp gives no pid for sandbox {sandbox.id} on {node.name}")
    return found


def _nsenter_argv(pid: int, argv: list[str]) -> list[str]:
    """Returns the nsenter command for argv in the network namespace of the process pid. Raises nothing."""
    return ["nsenter", f"--net=/proc/{pid}/ns/net", "--", *argv]


def _pod_dns_server(sandbox: "Inspect", label: str) -> str:
    """Returns the first DNS server that kubelet gives the pod: info.config.dns_config.servers of crictl
    inspectp (sandbox.raw). Raises NotFound if the sandbox has no DNS server, and InvalidValue if the
    server is not an IP address."""
    servers = dig(sandbox.raw or {}, "info", "config", "dns_config", "servers")
    if not isinstance(servers, list) or not servers or not isinstance(servers[0], str):
        raise NotFound(f"{label}: crictl inspectp gives no DNS server for sandbox {sandbox.id}")
    return _values.ip_address(servers[0])


def _dig_document(out: str, label: str) -> dict[str, Any]:
    """Returns the last YAML document of the output of dig +yaml: the reply (type MESSAGE), or the error
    (type DIG_ERROR). Raises JSONError if the output is not YAML, or its last document is not a mapping."""
    try:
        docs = yaml.safe_load(out)
    except yaml.YAMLError as e:
        raise JSONError(f"{label}: dig: the output is not YAML: {e}") from e
    if not isinstance(docs, list) or not docs or not isinstance(docs[-1], dict):
        raise JSONError(f"{label}: dig: the output is not a list of YAML documents: {out[:200]!r}")
    return docs[-1]


def _dig_answer(name: str, type_: str, server: str, doc: dict[str, Any], label: str, raw: bool) -> "DnsAnswer":
    """Returns the DnsAnswer of the last YAML document of dig +yaml. answers has the data of each answer record
    of the type of the query. time_ms is the time from the query to the reply (dig gives milliseconds).
    Raises JSONError if the document is not a reply."""
    reply = doc.get("message")
    data = reply.get("response_message_data") if isinstance(reply, dict) else None
    if not isinstance(reply, dict) or not isinstance(data, dict) or not isinstance(data.get("status"), str):
        raise JSONError(f"{label}: dig: the output has no reply: {str(doc)[:200]}")
    answers = []
    section = data.get("ANSWER_SECTION")
    for record in section if isinstance(section, list) else []:
        fields = str(record).split()  # "<name> <ttl> IN <type> <data>"
        if len(fields) > 4 and fields[3] == type_:
            answers.append(" ".join(fields[4:]))
    sent, received = reply.get("query_time"), reply.get("response_time")
    time_ms = None
    if isinstance(sent, datetime) and isinstance(received, datetime):
        time_ms = (received - sent).total_seconds() * 1000
    address = str(reply.get("response_address") or server)
    return DnsAnswer(name, type_, address, data["status"], answers, time_ms, raw=raw_data(raw, doc))


# A process in the last column of ss: ("name",pid=123,fd=4).
_SS_PROCESS = re.compile(r'\("((?:[^"\\]|\\.)*)",pid=(\d+),')


def _socket(label: str, line: str, raw: bool = False) -> Socket:
    """Returns the Socket of one line of ss -H -l -n -t -u -p: the protocol, the state, the two queues, the
    local and the peer address, and the processes (.raw: the line with raw=True). Raises JSONError if the
    line has fewer than six fields, or a port that is not a number or "*"."""
    fields = line.split(None, 6)
    if len(fields) < 6:
        raise JSONError(f"{label}: ss: a line of a wrong form: {line[:200]!r}")
    local = fields[4]
    address, _, port = local.rpartition(":")
    if not address or not (port.isdigit() or port == "*"):
        raise JSONError(f"{label}: ss: a local address of a wrong form: {local!r}")
    address, _, device = address.partition("%")
    processes = [
        SocketProcess(m.group(1), int(m.group(2))) for m in _SS_PROCESS.finditer(fields[6] if len(fields) > 6 else "")
    ]
    return Socket(
        protocol=fields[0],
        state=fields[1],
        address=address.strip("[]"),
        device=device.strip("[]"),
        port=int(port) if port.isdigit() else None,
        processes=processes,
        raw=raw_data(raw, line),
    )


def _route(label: str, obj: dict[str, Any], raw: bool = False) -> Route:
    """Returns the Route of one object of ip -j route (.raw: the object with raw=True). A field that is
    missing has its empty value, but dst: ip shows it for each route ("default" or a prefix). A next hop that
    is not an object is left out. Raises JSONError if the route has no dst."""
    metric = obj.get("metric")
    hops = obj.get("nexthops")
    return Route(
        destination=_required_text(obj, "dst", f"{label}: ip -j route"),
        gateway=str(obj.get("gateway") or ""),
        device=str(obj.get("dev") or ""),
        protocol=str(obj.get("protocol") or ""),
        scope=str(obj.get("scope") or ""),
        source=str(obj.get("prefsrc") or ""),
        metric=_whole_int(metric),
        type=str(obj.get("type") or ""),
        flags=_str_list(obj.get("flags")),
        nexthops=[_next_hop(h) for h in hops if isinstance(h, dict)] if isinstance(hops, list) else [],
        raw=raw_data(raw, obj),
    )


def _next_hop(obj: dict[str, Any]) -> NextHop:
    """Returns the NextHop of one object of "nexthops" in ip -j route. A field that is missing has its empty
    value. Raises nothing."""
    return NextHop(
        gateway=str(obj.get("gateway") or ""),
        device=str(obj.get("dev") or ""),
        weight=_whole_int(obj.get("weight")),
        flags=_str_list(obj.get("flags")),
    )


def _prefix(obj: dict[str, Any], key: str) -> str:
    """Returns the address of a rule with its prefix length, if ip shows one ("10.0.0.0/8"), or "". Raises
    nothing."""
    address = str(obj.get(key) or "")
    length = _whole_int(obj.get(f"{key}len"))
    return f"{address}/{length}" if address and length is not None else address


def _route_rule(label: str, obj: dict[str, Any], raw: bool = False) -> RouteRule:
    """Returns the RouteRule of one object of ip -j rule (.raw: the object with raw=True). Raises JSONError
    if the rule has no priority."""
    priority = _whole_int(obj.get("priority"))
    if priority is None:
        raise JSONError(f"{label}: ip -j rule: a rule with no priority: {obj}")
    fwmark = str(obj.get("fwmark") or "")
    if fwmark and obj.get("fwmask"):
        fwmark += f"/{obj.get('fwmask')}"
    return RouteRule(
        priority=priority,
        source=_prefix(obj, "src"),
        destination=_prefix(obj, "dst"),
        iif=str(obj.get("iif") or ""),
        oif=str(obj.get("oif") or ""),
        fwmark=fwmark,
        table=str(obj.get("table") or ""),
        action=str(obj.get("action") or ""),
        raw=raw_data(raw, obj),
    )


def _fdb_entry(label: str, device: str, obj: dict[str, Any], raw: bool = False) -> FdbEntry:
    """Returns the FdbEntry of one object of bridge -j fdb show dev <device> (.raw: the object with
    raw=True). bridge leaves out the device when the command names it. Raises JSONError if the entry has no
    mac."""
    vlan = obj.get("vlan")
    return FdbEntry(
        mac=_required_text(obj, "mac", f"{label}: bridge -j fdb show dev {device}"),
        device=str(obj.get("ifname") or device),
        destination=str(obj.get("dst") or ""),
        vlan=_whole_int(vlan),
        master=str(obj.get("master") or ""),
        state=str(obj.get("state") or ""),
        flags=_str_list(obj.get("flags")),
        raw=raw_data(raw, obj),
    )


def _neighbor(label: str, obj: dict[str, Any], raw: bool = False) -> Neighbor:
    """Returns the Neighbor of one object of ip -j neigh (.raw: the object with raw=True). Raises JSONError if
    the neighbor has no dst."""
    return Neighbor(
        address=_required_text(obj, "dst", f"{label}: ip -j neigh"),
        device=str(obj.get("dev") or ""),
        mac=str(obj.get("lladdr") or ""),
        states=_str_list(obj.get("state")),
        router="router" in obj,
        raw=raw_data(raw, obj),
    )
