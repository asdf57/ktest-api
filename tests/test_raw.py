"""The rule for raw data: each class that ktest-api builds from the output of a command or an API
has .raw: None unless the call has raw=True, then the source as it came. A raw field never takes part
in ==, hash() or repr(), so frozen classes stay hashable and a repr stays short. test_raw_flag.py
tests the flag of each method."""

import dataclasses
import inspect
import unittest
from typing import Any

import public_calls

import ktest_api
from ktest_api import device

MODULES = (ktest_api, *public_calls.public_modules())  # each public module: a new module is in the test

# The classes that are a part of a class with raw: the raw of the parent holds their source. Each part and
# its parent (or the part that holds it).
PARTS = {
    "Taint": "K8sNode",
    "NodeCondition": "K8sNode",
    "Toleration": "Pod",
    "PodContainer": "Pod",
    "SocketProcess": "Socket",
    "Vxlan": "Interface",
    "NextHop": "Route",
    "PodUsage": "NodeUsage",
    "ContainerUsage": "PodUsage",
    "InterfaceUsage": "NodeUsage",
    "ServicePort": "ServiceEndpoints",
    "Endpoint": "ServiceEndpoints",
    "EndpointPort": "Endpoint",
    "AptChange": "AptEvent",
    "NftTable": "NftRuleset",
    "NftChain": "NftRuleset",
    "NftRule": "NftRuleset",
    "HealthCheck": "Health",
}

# The classes with no source of their own to keep, and why. None of them is built from the output of one
# command or one API answer: no from_raw() and no parse function gives them.
COMPUTED = {
    "Boot": "ktest-api measures it: the boot IDs and the times of a reboot",
    "BootTimeline": "ktest-api computes it from systemd-analyze, systemctl and the times of files",
    "ProbeResult": "ktest-api measures it with ping, ip route get and tcpdump: .errors keeps their failures",
    "TcState": "a set of Qdisc and TcFilter objects: each has its own raw",
    "Journal": "a set of JournalEntry objects: each has its own raw",
    "Expectation": "the judgement of a check, not data of a site",
    "WaitResult": "the result of a wait: .state is the last state as the source sent it",
    "Handle": "the old state of a change, for undo()",
    "Result": "the output of a command as it came",
    "FileContent": ".text is the data as the node sends it",
    "LogText": ".text is the data as the API sends it",
    "LogLine": ".text is the data as the source sends it",
    "Mlx": "a handle of a device: its methods read the data",
    "Target": "an address that the caller gives",
    "Arrival": "a part of ProbeResult: ktest-api measures it",
    "Limits": "settings of the caller, not data of a site",
    "SharedConnectionConfig": "settings of the caller, not data of a site",
    "Reference": "a name that the caller gives",
    "Nodes": "a live client, not data",
    "Node": "a live client, not data",
}

# The classes that a parse function gives, with a field that holds the source as it came, in place of raw.
SOURCE_KEPT = {"InventoryEntry": "hostvars"}  # the variables of the host, as ansible-inventory sends them

NO_RAW = set(PARTS) | set(COMPUTED) | set(SOURCE_KEPT)


def public_dataclasses() -> list[Any]:
    found = {}
    for module in MODULES:
        for name, obj in vars(module).items():
            if inspect.isclass(obj) and dataclasses.is_dataclass(obj) and not name.startswith("_"):
                found[obj.__qualname__ + obj.__module__] = obj
    return list(found.values())


class RawTest(unittest.TestCase):
    def test_raw_is_not_compared_or_shown(self) -> None:
        checked = 0
        for cls in public_dataclasses():
            for f in dataclasses.fields(cls):
                if f.name == "raw":
                    checked += 1
                    with self.subTest(cls=cls.__name__):
                        self.assertFalse(f.compare)
                        self.assertFalse(f.repr)
        self.assertGreaterEqual(checked, 10)

    def test_each_parsed_class_has_raw(self) -> None:
        for cls in public_dataclasses():
            if cls.__name__ in NO_RAW or cls.__module__.split(".")[-1].startswith("_"):
                continue
            with self.subTest(cls=cls.__name__):
                self.assertIn("raw", [f.name for f in dataclasses.fields(cls)])

    def test_frozen_classes_are_hashable(self) -> None:
        vf = device.Vf(0, "", "aa", 0, False, False, "auto", raw={"vf": 0})
        self.assertEqual(hash(vf), hash(device.Vf(0, "", "aa", 0, False, False, "auto", raw={"other": 1})))
        self.assertEqual(len({vf}), 1)

    def test_a_part_is_in_a_field_of_its_parent(self) -> None:
        classes = {c.__name__: c for c in public_dataclasses()}
        for part, parent in PARTS.items():
            with self.subTest(part=part):
                fields = dataclasses.fields(classes[parent])
                self.assertIn(part, " ".join(str(f.type) for f in fields), f"{parent} has no field of {part}")
                root = parent
                while root in PARTS:
                    root = PARTS[root]
                self.assertIn("raw", [f.name for f in dataclasses.fields(classes[root])], f"{root} has no raw")

    def test_no_computed_class_is_built_from_a_source(self) -> None:
        for name in COMPUTED:
            with self.subTest(cls=name):
                cls = next((c for c in public_classes() if c.__name__ == name), None)
                self.assertIsNotNone(cls, f"{name} is not a public class")
                self.assertFalse(hasattr(cls, "from_raw"), f"{name} has from_raw(): give it raw")
                for fn in parse_functions():
                    returns = str(inspect.signature(fn).return_annotation)
                    self.assertNotRegex(returns, rf"\b{name}\b", f"{fn.__name__} gives {name}: give it raw")

    def test_a_class_that_keeps_its_source_has_the_field(self) -> None:
        classes = {c.__name__: c for c in public_dataclasses()}
        for name, kept in SOURCE_KEPT.items():
            with self.subTest(cls=name):
                types = {f.name: str(f.type) for f in dataclasses.fields(classes[name])}
                self.assertIn("dict[str, Any]", types.get(kept, ""))


def public_classes() -> list[type]:
    """The public classes of the modules. Raises nothing."""
    return [o for m in MODULES for n, o in vars(m).items() if inspect.isclass(o) and not n.startswith("_")]


def parse_functions() -> list[Any]:
    """The parse functions of the modules: each module-level function whose name starts with "parse". Raises
    nothing."""
    return [o for m in MODULES for n, o in vars(m).items() if n.startswith("parse") and inspect.isfunction(o)]


if __name__ == "__main__":
    unittest.main()
