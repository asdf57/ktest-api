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

import logging
import re
import shlex
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, override

import yaml

from . import _stderr, _values
from ._json import dig, field_int, items
from ._net_interface import DriverInfo, Feature, Interface, InterfaceStats, LinkInfo, Size, Vxlan
from ._net_nft import NftChain, NftRule, NftRuleset, NftTable, parse_iptables_save
from ._net_probe import (
    MAX_MTU,
    MIN_MTU,
    REPLY_WAIT,
    TCPDUMP_EACH,
    Arrival,
    Expectation,
    Probe,
    ProbeResult,
    Target,
    _why,
)
from ._net_tc import TC_DIRECTIONS, Qdisc, TcAction, TcFilter, TcState, parse_filter, parse_qdisc
from ._util import raw_data, seconds
from .errors import CommandFailed, InvalidValue, JSONError, NotFound
from .limits import refuse_write
from .result import Handle

__all__ = [
    "MAX_MTU",
    "MIN_MTU",
    "PID_MAX",
    "REPLY_WAIT",
    "TC_DIRECTIONS",
    "TCPDUMP_EACH",
    "Arrival",
    "DnsAnswer",
    "DriverInfo",
    "Expectation",
    "FdbEntry",
    "Feature",
    "Interface",
    "InterfaceStats",
    "LinkInfo",
    "Neighbor",
    "NetNS",
    "NextHop",
    "NftChain",
    "NftRule",
    "NftRuleset",
    "NftTable",
    "Probe",
    "ProbeResult",
    "Qdisc",
    "Route",
    "RouteRule",
    "Size",
    "Socket",
    "SocketProcess",
    "Target",
    "TcAction",
    "TcFilter",
    "TcState",
    "Vxlan",
    "parse_filter",
    "parse_iptables_save",
    "parse_qdisc",
]

if TYPE_CHECKING:
    from ._util import Duration
    from .cri import Inspect
    from .kubernetes import Pod
    from .node import Node
    from .result import Result

log = logging.getLogger("ktest_api")

# The most pid of Linux (PID_MAX_LIMIT of a 64-bit kernel).
PID_MAX = 4194304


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


def _whole_int(value: Any) -> int | None:
    """Returns value if it is an int and not a bool, else None. Raises nothing."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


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
