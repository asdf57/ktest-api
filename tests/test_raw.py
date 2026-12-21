"""The rule for raw data: each class that ktest-api builds from the output of a command or an API
has .raw: None unless the call has raw=True, then the source as it came. A raw field never takes part
in ==, hash() or repr(), so frozen classes stay hashable and a repr stays short. test_raw_flag.py
tests the flag of each method."""

import dataclasses
import inspect
import unittest
from typing import Any

import ktest_api
from ktest_api import concourse, cri, deb, device, journal, kernel, kubernetes, net, node, osb, systemd

MODULES = (ktest_api, concourse, cri, deb, device, journal, kernel, kubernetes, net, node, osb, systemd)

# Classes that ktest-api computes itself, that hold a live object, or that are a part of a class with
# raw (Taint of K8sNode), or whose data is the raw data (InventoryEntry.hostvars): no source of their own to keep.
COMPUTED = {
    "BootTimeline",
    "Boot",
    "Device",
    "Expectation",
    "Handle",
    "InventoryEntry",
    "Journal",
    "Mlx",
    "MlxParam",
    "ProbeResult",
    "Result",
    "Taint",
    "Toleration",  # a part of Pod: Pod.raw is the API object
    "PodContainer",
    "NodeCondition",
    "SocketProcess",  # a part of Socket: Socket.raw is the line of ss
    "Vxlan",  # a part of Interface: Interface.raw is the object of ip
    "NextHop",  # a part of Route: Route.raw is the object of ip
    "ContainerUsage",  # a part of NodeUsage: NodeUsage.raw is the stats summary
    "PodUsage",
    "InterfaceUsage",
    "ServicePort",  # a part of ServiceEndpoints: ServiceEndpoints.raw is the Service and its slices
    "Endpoint",
    "EndpointPort",
    "AptChange",  # a part of AptEvent: AptEvent.raw is the stanza
    "NftTable",  # a part of NftRuleset: NftRuleset.raw is the output of nft
    "NftChain",
    "NftRule",
    "HealthCheck",  # a part of Health: Health.raw is the text of readyz and livez
    "Target",
    "TcState",
    "VfCount",
    "WaitResult",
    "FileContent",  # .text is the data as the node sends it
    "LogText",  # .text is the data as the API sends it
    "LogLine",  # .text is the data as the source sends it
    "Limits",  # settings of the caller, not data of a site
    "SharedConnectionConfig",  # settings of the caller, not data of a site
    "Arrival",
    "Reference",
    "Nodes",
    "Node",
}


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
            if cls.__name__ in COMPUTED or cls.__module__.split(".")[-1].startswith("_"):
                continue
            with self.subTest(cls=cls.__name__):
                self.assertIn("raw", [f.name for f in dataclasses.fields(cls)])

    def test_frozen_classes_are_hashable(self) -> None:
        vf = device.Vf(0, "", "aa", 0, False, False, "auto", raw={"vf": 0})
        self.assertEqual(hash(vf), hash(device.Vf(0, "", "aa", 0, False, False, "auto", raw={"other": 1})))
        self.assertEqual(len({vf}), 1)


if __name__ == "__main__":
    unittest.main()
