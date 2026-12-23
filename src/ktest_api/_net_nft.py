"""nftables and iptables-save models and parsers for net.py."""

import collections
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from . import _values
from ._json import field_int, field_list, json_object
from ._util import raw_data
from .errors import JSONError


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
