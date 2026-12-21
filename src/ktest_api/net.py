"""Network namespaces and network checks. A node has a host network namespace (node.netns). A pod
has one network namespace (Platform.pod_netns(pod)), which ktest-api enters from the node of the pod:

    a, b = t.k8s.pods("demo")
    a.netns.probe(b.netns).run().expect_reachable()                 # ping from a's netns to b's IP
    a.netns.probe(b.netns).run().expect_path(arrives_on="eth0")     # seen arriving on b's eth0
    node.netns.probe(other.netns.at("eth0.100")).via("eth0.100").run().expect_unreachable()
    node.netns.tc("eth0").expect_filter("ingress", kind="flower", match={"keys": {"ip_proto": "icmp"}}, offloaded=False)

Commands run with
the node's own tools (ip, ping, tcpdump, tc), so they work in any pod, even one
whose image has no shell.
"""

import json
import math
import re
import shlex
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, override

from . import _values
from .errors import CommandFailed, Error, InvalidValue, JSONError, NotFound
from .device import Device, colon_pairs, device_at, raise_if_gone
from ._json import dig, items, plain
from ._util import raw_data

if TYPE_CHECKING:
    from ._util import Duration
    from .kubernetes import Pod
    from .node import Node
    from .result import Result

# Echo requests ping sends 0.2 s apart; a reply is waited for at most this long.
REPLY_WAIT = 2
# Runs one tcpdump on each interface that is up, all at the same time, and writes each line with its
# interface first. "$1" is the seconds to listen, "$2" the count of packets, "$3" the filter. This is
# the one command of ktest-api that needs a shell: the listeners must run in parallel, and one SSH
# session for each interface can go over the MaxSessions limit of sshd. The text is fixed: the values
# are arguments, not parts of the script.
TCPDUMP_EACH = r"""command -v tcpdump > /dev/null || { echo 'tcpdump is not installed'; exit 0; }
for i in $(ip -o link show up | awk -F': ' '{print $2}' | cut -d@ -f1); do
  timeout "$1" tcpdump -i "$i" -nn -l -q -c "$2" "$3" 2>&1 | sed -u "s/^/$i /" &
done
wait"""


@dataclass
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
    driver: str
    version: str
    firmware: str  # "" if the driver reports none
    bus: str  # the device address, for example "0000:3b:00.0"; "" for a virtual interface
    raw: dict[str, str] | None = field(
        default=None, compare=False, repr=False
    )  # all the "key: value" lines of ethtool -i


@dataclass(frozen=True)
class LinkInfo:
    speed_mbps: int | None  # None if the speed is unknown
    duplex: str | None  # "full", "half", or None if unknown
    autoneg: bool | None
    up: bool  # "Link detected: yes"
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)  # all the "key: value" lines of ethtool


@dataclass(frozen=True)
class Feature:
    on: bool
    fixed: bool  # the driver cannot change it
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Limit:
    current: int
    max: int
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Interface:
    """A network interface (a Linux net_device) of a node or a pod. The fields come from ip -j -d addr.
    The methods are questions that run ethtool in the same network namespace. A method returns None if
    the driver does not support the question (for example rings() on a veth). A method raises NotFound
    if the interface does not exist any more: the question then has no object."""

    name: str
    kind: str  # "vlan", "veth", "bridge", "vxlan", ... ("" for a plain device)
    vlan_id: int | None
    mtu: int
    up: bool
    addresses: list[str]  # IPv4 and IPv6, without prefix length
    netns: "NetNS" = field(compare=False, repr=False)
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the object of ip -j -d addr

    def _ethtool_run(self, *args: str, sudo: bool = False) -> "tuple[str, Result]":
        """Run ethtool with args and the interface name in the namespace, with check=False. Returns the
        command as text and the Result. Raises NotFound if ethtool says "No such device" (not "No such
        device or address"): the interface is gone. Raises InvalidValue for a wrong interface name, and
        each error of NetNS.run (NotFound, CommandFailed, JSONError, Unreachable, WaitTimeout)."""
        argv = ["ethtool", *args, _values.ifname(self.name)]
        res = self.netns.run(argv, sudo=sudo, timeout=30, check=False)
        if not res.ok and "No such device" in res.stderr.replace("No such device or address", ""):
            raise NotFound(f"{self.netns.label}: the interface {self.name} does not exist any more")
        return shlex.join(argv), res

    def _ethtool(self, *args: str) -> str:
        """Returns the stdout of ethtool. Raises CommandFailed if ethtool fails, and each error of
        _ethtool_run."""
        cmd, res = self._ethtool_run(*args)
        if not res.ok:
            raise CommandFailed(self.netns.node.name, cmd, res)
        return res.stdout

    def _ethtool_optional(self, *args: str) -> str | None:
        """Returns the stdout of ethtool, or None if its stderr has "not supported" (case ignored).
        Raises CommandFailed for another failure of ethtool, and each error of _ethtool_run."""
        cmd, res = self._ethtool_run(*args)
        if res.ok:
            return res.stdout
        if "not supported" in res.stderr.lower():
            return None
        raise CommandFailed(self.netns.node.name, cmd, res)

    def driver(self, raw: bool = False) -> DriverInfo:
        """The driver of the interface (ethtool -i).
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The DriverInfo.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for another cause, or (in a pod) crictl fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        fields = colon_pairs(self._ethtool("-i"))
        return DriverInfo(
            fields.get("driver", ""),
            fields.get("version", ""),
            fields.get("firmware-version", ""),
            fields.get("bus-info", ""),
            raw=raw_data(raw, fields),
        )

    def link(self, raw: bool = False) -> LinkInfo:
        """The link state (ethtool).
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The LinkInfo. A field is None if ethtool does not report it.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for another cause, or (in a pod) crictl fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        fields = colon_pairs(self._ethtool())
        speed = re.match(r"(\d+)Mb/s", fields.get("Speed", ""))
        duplex = fields.get("Duplex", "").split(" ")[0].lower()
        autoneg = fields.get("Auto-negotiation")
        return LinkInfo(
            speed_mbps=int(speed.group(1)) if speed else None,
            duplex=duplex if duplex in ("full", "half") else None,
            autoneg=None if autoneg is None else autoneg == "on",
            up=fields.get("Link detected") == "yes",
            raw=raw_data(raw, fields),
        )

    def features(self, raw: bool = False) -> dict[str, Feature]:
        """The offload features (ethtool -k), for example {"tcp-segmentation-offload": Feature(on=True,
        fixed=False)}.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The features by name.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for another cause, or (in a pod) crictl fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        found: dict[str, Feature] = {}
        for line in self._ethtool("-k").splitlines()[1:]:
            name, sep, rest = line.strip().partition(": ")
            if sep and rest.split(" ")[0] in ("on", "off"):
                found[name] = Feature(
                    on=rest.startswith("on"), fixed="[fixed]" in rest, raw=raw_data(raw, {name: rest})
                )
        return found

    def rings(self, raw: bool = False) -> dict[str, Limit] | None:
        """The ring sizes (ethtool -g), for example {"rx": Limit(current=1024, max=8192)}. A name with spaces
        gets "-" ("rx-mini").
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The ring sizes, or None if the driver does not support the question: the stderr of ethtool
            has "not supported" (a text match, case ignored). An interface that is gone raises NotFound.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl
                fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        out = self._ethtool_optional("-g")
        return None if out is None else _limits(out, raw)

    def channels(self, raw: bool = False) -> dict[str, Limit] | None:
        """The queue counts (ethtool -l), for example {"combined": Limit(current=8, max=63)}.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The queue counts, or None if the driver does not support the question: the stderr of ethtool
            has "not supported" (a text match, case ignored). An interface that is gone raises NotFound.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl
                fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        out = self._ethtool_optional("-l")
        return None if out is None else _limits(out, raw)

    def coalesce(self) -> dict[str, str] | None:
        """The interrupt coalescing settings (ethtool -c), for example {"rx-usecs": "8", "adaptive-rx": "on",
        "cqe-mode-rx": "on"}.

        Returns:
            The settings, or None if the driver does not support the question: the stderr of ethtool
            has "not supported" (a text match, case ignored). An interface that is gone raises NotFound.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl
                fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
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
        return found

    def pause(self) -> dict[str, bool] | None:
        """The pause frame settings (ethtool -a), for example {"autonegotiate": False, "rx": True, "tx": True}.

        Returns:
            The settings, or None if the driver does not support the question: the stderr of ethtool
            has "not supported" (a text match, case ignored). An interface that is gone raises NotFound.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl
                fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        out = self._ethtool_optional("-a")
        if out is None:
            return None
        return {k.lower(): v == "on" for k, v in colon_pairs(out).items() if v in ("on", "off")}

    def stats(self) -> dict[str, int] | None:
        """The driver counters (ethtool -S), for example {"rx_packets": 123}.

        Returns:
            The counters, or None if the driver does not support the question: the stderr of ethtool
            has "not supported" (a text match, case ignored). An interface that is gone raises NotFound.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for a cause other than "not supported", or (in a pod) crictl
                fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        out = self._ethtool_optional("-S")
        if out is None:
            return None
        return {k: int(v) for k, v in colon_pairs(out).items() if v.lstrip("-").isdigit()}

    def module(self) -> dict[str, str] | None:
        """The data of the plugged transceiver module (ethtool -m, under sudo).

        Returns:
            The module data, or None if the interface has no module or the driver does not support the
            question: the stderr of ethtool has "not supported", "Input/output error" or "No such device
            or address" (a text match). An interface that is gone raises NotFound.

        Raises:
            NotFound: the interface does not exist any more (ethtool says "No such device"), or the
                namespace is of a pod that has no ready sandbox now.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: ethtool fails for another cause, or (in a pod) crictl fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        cmd, res = self._ethtool_run("-m", sudo=True)
        if res.ok:
            return colon_pairs(res.stdout)
        if any(e in res.stderr for e in ("not supported", "Input/output error", "No such device or address")):
            return None
        raise CommandFailed(self.netns.node.name, cmd, res)

    def device(self) -> Device | None:
        """The hardware behind the interface: its PCI function (or other bus device).

        Returns:
            The Device, or None for an interface that exists and has no device (veth, bridge, vxlan, lo),
            and for an interface in a pod (nothing runs).

        Raises:
            NotFound: the interface does not exist any more: /sys/class/net/<name> is not there.
            InvalidValue: the interface name has a wrong form. Nothing runs.
            CommandFailed: find or grep fails when it reads /sys, or `test -e` fails.
            JSONError: the numa_node of the device is not a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        if self.netns.pod is not None:
            return None
        path = f"/sys/class/net/{_values.ifname(self.name)}"
        found = device_at(self.netns.node, f"{path}/device")
        if found is None:
            raise_if_gone(self.netns.node, path, f"the interface {self.name}")
        return found


def _limits(text: str, raw: bool = False) -> dict[str, Limit]:
    """Returns the Limits in the two sections of ethtool -g and -l: "Pre-set maximums" and "Current
    hardware settings". A name with no maximum is left out. .raw holds the two values with raw=True. Raises
    nothing."""
    maxes: dict[str, int] = {}
    current: dict[str, int] = {}
    section: dict[str, int] | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Pre-set maximums"):
            section = maxes
        elif stripped.startswith("Current hardware settings"):
            section = current
        elif section is not None:
            key, sep, value = stripped.partition(":")
            if sep and value.strip().isdigit():
                section[key.strip().lower().replace(" ", "-")] = int(value.strip())
    return {
        k: Limit(v, maxes[k], raw_data(raw, {"current": str(v), "max": str(maxes[k])}))
        for k, v in current.items()
        if k in maxes
    }


def parse_iptables_save(text: str) -> dict[str, list[str]]:
    """Read the iptables-save output of one table.

    Returns:
        The rules by chain. A chain with no rules has an empty list.

    Raises:
        Nothing."""
    chains: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.startswith(":"):
            chains.setdefault(line[1:].split(" ", 1)[0], [])
        elif line.startswith("-A "):
            chain, _, rule = line[3:].partition(" ")
            chains.setdefault(chain, []).append(rule)
    return chains


class NetNS:
    """A network namespace: the host namespace of a node (node.netns), or the namespace of a pod
    (Platform.pod_netns(pod)). The commands run on the node, with the tools of the node. They enter the namespace
    of a pod with nsenter, as root. Thus a pod needs no tools."""

    def __init__(self, node: "Node", pod: "Pod | None" = None) -> None:
        """The host namespace of node, or the namespace of pod on node. Nothing runs. Raises nothing."""
        self.node = node  # the node that the namespace is on
        self.pod = pod  # None for the host namespace of the node
        self.label = pod.label if pod is not None else node.name  # the name in check names and in the log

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
        a pod, the command runs under sudo, because nsenter needs root. The method finds the ready sandbox of
        the pod and its pid on each call. Thus it follows a new sandbox and never uses an old pid.

        Returns:
            The Result: rc, stdout, stderr and the duration. With check=False, also when the exit code
            is not 0.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: check=True and the exit code is not 0, or (in a pod) crictl fails when it
                finds the sandbox.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in `timeout`, or crictl does not end in time."""
        if self.pod is None:
            return self.node.run(argv, sudo=sudo, timeout=timeout, stdin=stdin, check=check)
        res = self.node.run(_nsenter(self.node, self.pod, argv), sudo=True, timeout=timeout, stdin=stdin, check=False)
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
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: iptables-save fails, or (in a pod) crictl fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        return parse_iptables_save(self.run(["iptables-save", "-t", _values.table(table)], sudo=True).stdout)

    def interfaces(self, raw: bool = False) -> list[Interface]:
        """The interfaces of the namespace (ip -j -d addr). In the host namespace, ip runs as the SSH user.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The interfaces. The list is empty if ip shows none.

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: ip fails, or (in a pod) crictl fails.
            JSONError: the output of ip is not JSON, or has an unexpected form (for example an interface
                with no name), or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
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
            JSONError: the output of ip is not JSON, or has an unexpected form, or (in a pod) the output
                of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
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
            JSONError: the output of ip is not JSON, or has an unexpected form, or (in a pod) the output
                of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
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
            Nothing."""
        return Target(self, "", ifname)

    def probe(self, destination: "NetNS | Target | str") -> "Probe":
        """Start building a probe from this namespace. Its run() sends it. The destination is a namespace (its
        first IPv4 address), a Target (other.at(ifname)) or an address. Nothing runs yet.

        Returns:
            The Probe. Nothing is sent yet.

        Raises:
            Nothing."""
        return Probe(self, _target(destination))

    def tc(self, dev: str, raw: bool = False) -> "TcState | None":
        """The tc qdiscs and filters on one device in this namespace (tc -j -s -d), under sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The TcState, or None if the device does not exist: the stderr of tc qdisc show has "Cannot
            find device" (a text match).

        Raises:
            NotFound: the namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: tc fails for another cause (also tc filter show for a device that is deleted
                after tc qdisc show), or (in a pod) crictl fails.
            JSONError: the output of tc is not JSON, or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        argv = ["tc", "-j", "-s", "-d", "qdisc", "show", "dev", dev]
        qdiscs = self.run(argv, timeout=30, sudo=True, check=False)
        if not qdiscs.ok and "Cannot find device" in qdiscs.stderr:
            return None
        if not qdiscs.ok:
            raise CommandFailed(self.label, shlex.join(argv), qdiscs)
        filters: dict[str, list[TcFilter]] = {}
        for direction in TC_DIRECTIONS:
            out = self.run(["tc", "-j", "-s", "-d", "filter", "show", "dev", dev, direction], timeout=30, sudo=True)
            # tc shows a line for each pref with no options; the filter itself is the line with options.
            filters[direction] = [parse_filter(e, direction, raw) for e in out.json_list() if "options" in e]
        return TcState(self, dev, [parse_qdisc(q, raw) for q in qdiscs.json_list()], filters)


@dataclass(frozen=True)
class Target:
    netns: NetNS | None  # None: a plain address, nothing observed at the far end
    address: str
    ifname: str | None = None


def _target(destination: "NetNS | Target | str") -> Target:
    """Returns the destination as a Target: a Target as it is, a str as an address, a NetNS with no
    address yet. Raises nothing."""
    if isinstance(destination, Target):
        return destination
    if isinstance(destination, str):
        return Target(None, destination)
    return Target(destination, "")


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
    """An ICMP probe being built: from a namespace to a target, optionally through one interface, with a
    packet size (Don't Fragment set) and a count. Nothing is sent until run()."""

    def __init__(self, source: NetNS, target: Target) -> None:
        """A probe from source to target with 3 echo requests. Nothing is sent. Raises nothing."""
        self.source = source
        self.target = target
        self._via: str | None = None
        self._count = 3

    def via(self, ifname: str) -> "Probe":
        """Send through this interface of the source (ping -I).

        Returns:
            The same Probe.

        Raises:
            Nothing."""
        self._via = ifname
        return self

    def count(self, n: int) -> "Probe":
        """Set the number of echo requests (default 3).

        Returns:
            The same Probe.

        Raises:
            Nothing."""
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

    def _ping(self, size: int | None) -> str:
        """Send the pings under sudo, with check=False. Returns the output of ping (stdout, then stderr),
        also when ping fails. Raises each error of NetNS.run: NotFound (a pod with no ready sandbox),
        CommandFailed and JSONError (crictl), Unreachable and WaitTimeout."""
        argv = ["ping", "-n", "-c", str(self._count), "-i", "0.2", "-W", str(REPLY_WAIT)]
        if self._via:
            argv += ["-I", self._via]
        if size:
            argv += ["-M", "do", "-s", str(size - 28)]  # 20 bytes IP header + 8 bytes ICMP header
        res = self.source.run(
            [*argv, self.target.address], timeout=self._count + REPLY_WAIT + 30, check=False, sudo=True
        )
        return res.stdout + res.stderr

    def run(self) -> "ProbeResult":
        """Send the probe: ip route get, then ping. If the target is a namespace, tcpdump there records the
        interface that each echo request arrives on. A failed ip or tcpdump goes into result.errors. ip, ping
        and tcpdump run under sudo.

        Returns:
            The ProbeResult. It is a measurement: a probe with no replies is a result, not an exception.
            A failed ip route get or tcpdump (a command that ends with an exit code that is not 0) is in
            result.errors, not an exception.

        Raises:
            NotFound: the target namespace has no IPv4 address (on the interface of at()), or the source
                or the target namespace is of a pod that has no ready sandbox now.
            CommandFailed: ip fails when it reads the address of the target namespace, or (in a pod)
                crictl fails.
            JSONError: the output of ip is not JSON, or (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node of the source or of the target.
            WaitTimeout: a command does not end in time.
            Error: the tcpdump thread on the target stops with an exception that is not an Error. The
                exception is the cause. An Error of the thread (one of the classes above) is raised as
                it is, after the ping."""
        self.target = _resolved(self.target)
        result = ProbeResult(self)
        route_cmd = ["ip", "-j", "route", "get", self.target.address]
        if self._via:
            route_cmd += ["oif", self._via]
        route = self.source.run(route_cmd, timeout=30, check=False, sudo=True)
        routes = route.json_list() if route.ok else []
        if not route.ok:
            result.errors.append(f"ip route get on {self.source.node.name}: {_why(route)}")
        if routes:
            result.out_interface = str(routes[0].get("dev") or "")
            result.source_address = str(routes[0].get("prefsrc") or "")
        watcher = None
        failures: list[Exception] = []
        if self.target.netns is not None:
            watcher = threading.Thread(target=_watch, args=(result, failures), daemon=True)
            watcher.start()
            time.sleep(1)  # let tcpdump start before the first packet
        result.output = self._ping(None)
        result.sent, result.received, result.rtt_avg, result.rtt_max = _parse_ping(result.output)
        if watcher is not None:
            watcher.join(timeout=REPLY_WAIT + 10)
        if failures:
            failure = failures[0]
            if isinstance(failure, Error):
                raise failure
            raise Error(f"{self.describe()}: tcpdump on the target fails: {failure!r}") from failure
        return result


def _watch(result: "ProbeResult", failures: list[Exception]) -> None:
    """Run result._watch_arrivals() in the thread of Probe.run(). Keep its exception in failures: Probe.run()
    raises it after the join. Raises nothing."""
    try:
        result._watch_arrivals()  # pylint: disable=protected-access  # one unit with ProbeResult
    except Exception as e:  # pylint: disable=broad-exception-caught  # Probe.run() raises it again
        failures.append(e)


def _why(result: "Result") -> str:
    """Returns the cause of a failed command: its stderr, or its exit code. Raises nothing."""
    return result.stderr.strip() or f"exit code {result.rc}"


def _parse_ping(output: str) -> tuple[int, int, float | None, float | None]:
    """Returns the sent and received counts, and the average and the largest round trip in ms, from the
    output of ping. A count is 0 and a time is None if ping does not show it. Raises nothing."""
    counts = re.search(r"(\d+) packets transmitted, (\d+) received", output)
    sent = 0
    received = 0
    if counts:
        sent = int(counts.group(1))
        received = int(counts.group(2))
    rtt = re.search(r"= [\d.]+/([\d.]+)/([\d.]+)/", output)
    if rtt is None:
        return sent, received, None, None
    return sent, received, float(rtt.group(1)), float(rtt.group(2))


@dataclass
class Arrival:
    interface: str
    source_address: str


@dataclass
class ProbeResult:  # pylint: disable=protected-access  # one unit with Probe
    """What a probe saw: replies and round trips at the source, the route it took out, and (when the target
    is a namespace) the interfaces the echo requests arrived on at the far end."""

    probe: Probe
    sent: int = 0
    received: int = 0
    rtt_avg: float | None = None  # ms
    rtt_max: float | None = None  # ms
    out_interface: str = ""
    source_address: str = ""
    arrivals: list[Arrival] = field(default_factory=list)
    output: str = ""
    errors: list[str] = field(default_factory=list)  # why a part of the probe saw nothing

    def _watch_arrivals(self) -> None:
        """Run tcpdump on each interface of the target namespace that is up, under sudo, and add each
        echo request seen to self.arrivals. A failed tcpdump goes into self.errors. Nothing happens for a
        target with no namespace. It runs in a thread of Probe.run(). Raises each error of NetNS.run
        (NotFound, CommandFailed, JSONError, Unreachable, WaitTimeout): _watch keeps it, and Probe.run()
        raises it again."""
        target = self.probe.target
        if target.netns is None:
            return
        # The ping sends one packet each 0.2 s and waits REPLY_WAIT for the last reply. An interface that
        # sees no packet listens until the end, so this time sets the duration of the probe.
        listen = REPLY_WAIT + 1 + math.ceil(self.probe._count * 0.2)
        # One tcpdump on each interface that is up. Thus each line has its interface with each version
        # of tcpdump (only tcpdump 4.99 and later writes the interface with -i any).
        packets = f"icmp[icmptype] = icmp-echo and dst host {target.address}"
        argv = ["sh", "-c", TCPDUMP_EACH, "sh", str(listen), str(self.probe._count), packets]
        out = target.netns.run(argv, timeout=listen + 30, check=False, sudo=True)
        if not out.ok:
            self.errors.append(f"tcpdump on {target.netns.node.name}: {_why(out)}")
        for line in out.stdout.splitlines():
            # eth0 16:50:01.123456 IP 10.244.1.2 > 10.244.0.5: ICMP echo request, ...
            if found := re.match(r"(\S+) \S+ IP (\S+) > ", line):
                self.arrivals.append(Arrival(found.group(1), found.group(2)))
            elif not re.match(r"\S+ (\s*$|tcpdump: verbose|listening on|\d+ packets? )", line):
                self.errors.append(f"tcpdump on {target.netns.node.name}: {line}")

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
        """Judge: nothing came back (for paths that must stay isolated, for example across VLANs).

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
        """Judge: less than `below` percent of the echoes were lost.

        Returns:
            The Expectation.

        Raises:
            Nothing."""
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
        """Judge: each echo came back in `max_below_ms` milliseconds.

        Returns:
            The Expectation.

        Raises:
            Nothing."""
        ok = self.rtt_max is not None and self.rtt_max < max_below_ms
        name = f"latency under {max_below_ms:g} ms: {self.probe.describe()}"
        return _expect(name, ok, self.probe.source.node.name, self._evidence())

    def expect_path(
        self, out: str | None = None, source: str | None = None, arrives_on: str | None = None
    ) -> Expectation:
        """Judge: the probe left through interface `out` with source address `source` (the route of the
        source), and its echo requests arrived on interface `arrives_on` at the far end (seen there by
        tcpdump).

        Returns:
            The Expectation.

        Raises:
            Nothing."""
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
            NotFound: the source namespace is of a pod that has no ready sandbox now (for example the pod is
                deleted), or crictl inspectp gives no pid for the sandbox.
            CommandFailed: (in a pod) crictl fails.
            JSONError: (in a pod) the output of crictl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: ping does not end in time."""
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
        again = ProbeResult(self.probe)
        again.output = self.probe._ping(size)  # pylint: disable=protected-access
        again.sent, again.received, again.rtt_avg, again.rtt_max = _parse_ping(again.output)
        return again


def _matches(actual: Any, wanted: Any) -> bool:
    """Returns True if each key of `wanted` is in `actual` with a matching value (recursively). Other keys
    are ignored. Raises nothing."""
    if isinstance(wanted, Mapping):
        if not isinstance(actual, dict):
            return False
        return all(key in actual and _matches(actual[key], value) for key, value in wanted.items())
    return bool(actual == plain(wanted))


def _interface(link: dict[str, Any], netns: NetNS, raw: bool = False) -> "Interface":
    """Returns the Interface of one object of ip -j -d addr (.raw: the object with raw=True). Raises
    JSONError if the object has no name, and ValueError or TypeError if the mtu is not a number
    (NetNS.interfaces turns them into JSONError)."""
    kind = str(dig(link, "linkinfo", "info_kind", default=""))
    vlan_id = dig(link, "linkinfo", "info_data", "id") if kind == "vlan" else None
    name = link.get("ifname")
    if not name:
        raise JSONError(f"{netns.label}: ip -j -d addr gives an interface with no name")
    return Interface(
        name=str(name),
        kind=kind,
        vlan_id=vlan_id if isinstance(vlan_id, int) else None,
        mtu=int(link.get("mtu") or 0),
        up="UP" in (link.get("flags") or []),
        addresses=[
            str(a.get("local")) for a in items(link, "addr_info") if a.get("scope") != "host" and a.get("local")
        ],
        raw=raw_data(raw, link),
        netns=netns,
    )


def _offloaded(options: dict[str, Any]) -> bool:
    """Returns True if the filter is in hardware: in_hw is set, and in_hw_count is above 0 where the
    kernel shows it. Raises nothing."""
    if options.get("not_in_hw") or not options.get("in_hw"):
        return False
    count = options.get("in_hw_count", 1)
    return not isinstance(count, int) or count > 0


def _int(value: Any) -> int:
    """Returns an int of tc, or 0 if tc shows none or another type. Raises nothing."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def parse_qdisc(obj: dict[str, Any], raw: bool = False) -> "Qdisc":
    """Read one qdisc of tc -j -s -d qdisc show.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The Qdisc. A field that tc does not show has its empty value.

    Raises:
        Nothing."""
    return Qdisc(
        kind=str(obj.get("kind") or ""),
        handle=str(obj.get("handle") or ""),
        parent="root" if obj.get("root") else str(obj.get("parent") or ""),
        options=dict(obj.get("options") or {}),
        bytes=_int(obj.get("bytes")),
        packets=_int(obj.get("packets")),
        drops=_int(obj.get("drops")),
        overlimits=_int(obj.get("overlimits")),
        backlog=_int(obj.get("backlog")),
        raw=raw_data(raw, obj),
    )


def parse_filter(obj: dict[str, Any], direction: str, raw: bool = False) -> "TcFilter":
    """Read one filter of tc -j -s -d filter show. Its actions are in options.actions.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The TcFilter. A field that tc does not show has its empty value.

    Raises:
        Nothing."""
    options = dict(obj.get("options") or {})
    handle = options.get("handle")
    return TcFilter(
        direction=direction,
        kind=str(obj.get("kind") or ""),
        protocol=str(obj.get("protocol") or ""),
        pref=_int(obj.get("pref")),
        chain=_int(obj.get("chain")),
        handle=handle if isinstance(handle, int) else None,
        in_hw=_offloaded(options),
        options=options,
        actions=[
            TcAction(
                kind=str(a.get("kind") or ""),
                bytes=_int(dig(a, "stats", "bytes")),
                packets=_int(dig(a, "stats", "packets")),
                drops=_int(dig(a, "stats", "drops")),
                raw=raw_data(raw, a),
            )
            for a in items(options, "actions")
        ],
        raw=raw_data(raw, obj),
    )


@dataclass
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


@dataclass
class TcAction:
    """One action of a tc filter, with its counters."""

    kind: str  # for example "gact", "mirred", "police"
    bytes: int
    packets: int
    drops: int
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the JSON object of tc


@dataclass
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


@dataclass
class TcState:
    """tc qdiscs and filters on one device, as read; expect_* record checks, packets() reads counters."""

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
            InvalidValue: direction is not "ingress" or "egress"."""
        if direction not in TC_DIRECTIONS:
            raise InvalidValue(f"tc direction {direction!r}: give ingress or egress")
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
            Nothing."""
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
            InvalidValue: direction is not "ingress" or "egress"."""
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
            InvalidValue: direction is not "ingress" or "egress"."""
        return sum(a.packets for f in self.find(direction, kind, match) for a in f.actions)


def _nsenter(node: "Node", pod: "Pod", argv: list[str]) -> list[str]:
    """Returns the nsenter command for argv in the network namespace of the pod: from the pid of its ready
    sandbox. crictl runs under sudo on each call.

    Raises NotFound if the pod has no ready sandbox (for example the pod is deleted), or if the runtime
    gives no pid. Raises CommandFailed if crictl fails, JSONError if its output has a wrong form, and
    Unreachable or WaitTimeout from SSH."""
    sandbox = node.cri.sandbox(pod)
    if sandbox is None or sandbox.state != "ready":
        raise NotFound(f"pod {pod.label}: no ready sandbox on {node.name}")
    found = node.cri.inspect(sandbox)
    pid = found.pid if found is not None else None
    if pid is None:
        raise NotFound(f"pod {pod.label}: crictl inspectp gives no pid for sandbox {sandbox.id} on {node.name}")
    return ["nsenter", f"--net=/proc/{pid}/ns/net", "--", *argv]
