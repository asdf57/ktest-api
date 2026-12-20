"""The rule for raw data: a class keeps .raw only when its source has more data than its typed fields.
A raw field never takes part in ==, hash() or repr(), so frozen classes stay hashable and a repr
stays short."""

import dataclasses
import inspect
import unittest
from typing import Any

import ktest_api
from ktest_api import cri, device, kubernetes, net, osb

MODULES = (ktest_api, cri, device, kubernetes, net, osb)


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

    def test_frozen_classes_are_hashable(self) -> None:
        vf = device.Vf(0, "", "aa", 0, False, False, "auto", raw={"vf": 0})
        self.assertEqual(hash(vf), hash(device.Vf(0, "", "aa", 0, False, False, "auto", raw={"other": 1})))
        self.assertEqual(len({vf}), 1)


if __name__ == "__main__":
    unittest.main()
