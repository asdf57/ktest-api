"""Traffic control (tc) qdisc and filter models, parsers, and TcState for net.py."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import _values
from ._json import dig, field_dict, field_int, items, plain
from ._net_probe import Expectation, _expect
from ._util import raw_data

if TYPE_CHECKING:
    from .net import NetNS

TC_DIRECTIONS = ("ingress", "egress")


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

    netns: "NetNS"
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
