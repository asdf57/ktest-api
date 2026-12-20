"""The private JSON helpers of the parsers: loads, dig, items and plain."""

import unittest

from ktest_api import JSONError
from ktest_api._json import dig, items, loads, loads_dict, loads_list, plain

POD = {
    "metadata": {"name": "web-0", "labels": {"app": "web"}},
    "spec": {"containers": [{"name": "app", "ports": [{"containerPort": 80}]}, {"name": "sidecar"}, "x"]},
    "status": {"phase": "Running", "reason": None},
}


class JsonTest(unittest.TestCase):
    def test_dig_follows_keys_and_indexes(self) -> None:
        self.assertEqual(dig(POD, "metadata", "name"), "web-0")
        self.assertEqual(dig(POD, "spec", "containers", 0, "ports", 0, "containerPort"), 80)

    def test_dig_gives_the_default_for_missing_null_or_another_type(self) -> None:
        self.assertEqual(dig(POD, "metadata", "namespace", default="default"), "default")
        self.assertEqual(dig(POD, "status", "reason", default=""), "")
        self.assertIsNone(dig(POD, "metadata", "name", "first"))
        self.assertIsNone(dig(POD, "spec", "containers", 9))

    def test_items_keeps_only_objects(self) -> None:
        self.assertEqual([c["name"] for c in items(POD, "spec", "containers")], ["app", "sidecar"])
        self.assertEqual(items(POD, "spec", "volumes"), [])

    def test_text_that_is_not_json_is_a_json_error(self) -> None:
        with self.assertRaises(JSONError):
            loads("not json")
        with self.assertRaisesRegex(JSONError, "stdout: not a JSON object"):
            loads_dict("[1]", "stdout")
        with self.assertRaisesRegex(JSONError, "not a JSON list of objects"):
            loads_list('[{"a": 1}, 2]', "stdout")
        self.assertEqual(loads_list("", "stdout"), [])

    def test_loads_and_plain(self) -> None:
        self.assertEqual(loads('{"a": [1, 2.5, null, true]}'), {"a": [1, 2.5, None, True]})
        self.assertEqual(plain({"t": (1, 2)}), {"t": [1, 2]})


if __name__ == "__main__":
    unittest.main()
