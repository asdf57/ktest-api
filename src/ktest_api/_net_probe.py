"""ICMP probes, tcpdump arrival capture, and Expectation for net.py."""

import ipaddress
import math
import re
import shlex
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import _values
from ._json import plain
from .errors import CommandFailed, Error, InvalidValue, JSONError, NotFound

if TYPE_CHECKING:
    from .net import NetNS
    from .result import Result

# ping sends the echo requests 0.2 s apart. ping waits this many seconds for each reply.
REPLY_WAIT = 2
# The MTU range of expect_mtu(): the least MTU of IPv4 (RFC 791), and the most size of an IP packet.
MIN_MTU = 68
MAX_MTU = 65535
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
class Target:
    """The destination of a probe: an address, and the namespace that has it, if known."""

    netns: "NetNS | None"  # None: a plain address, nothing observed at the far end
    address: str  # the IP address; "" until run() reads the address of the namespace
    ifname: str | None = None  # the interface of the namespace that has the address (at()); None: the first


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

    def __init__(self, source: "NetNS", target: Target) -> None:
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
