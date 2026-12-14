"""node.cri: the parsing of crictl output, recorded from crictl v1.11 to v1.37 on containerd 1.7 and 2.3."""

import pathlib
import unittest

from ktest_api import KtestError
from ktest_api.cri import parse_containers, parse_sandboxes, parse_version

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "crictl"
# The runtime, the crictl version and the CRI API version of each recording.
RECORDED = [
    ("containerd-1.7", "v1.11.0", "v1alpha2"),
    ("containerd-1.7", "v1.23.0", "v1alpha2"),
    ("containerd-1.7", "v1.24.0", "v1"),
    ("containerd-1.7", "v1.37.0", "v1"),
    ("containerd-2.3", "v1.24.0", "v1"),
    ("containerd-2.3", "v1.37.0", "v1"),
]


def _read(runtime: str, version: str, command: str) -> str:
    suffix = "txt" if command == "version" else "json"
    return (FIXTURES / f"{runtime}-{version}-{command}.{suffix}").read_text()


class TestRecordedVersions(unittest.TestCase):
    def test_version(self) -> None:
        for runtime, version, api in RECORDED:
            with self.subTest(runtime=runtime, crictl=version):
                got = parse_version(_read(runtime, version, "version"))
                self.assertEqual(got.crictl, version)
                self.assertEqual(got.runtime_name, "containerd")
                self.assertEqual(got.cri_api_version, api)

    def test_sandboxes(self) -> None:
        for runtime, version, _ in RECORDED:
            with self.subTest(runtime=runtime, crictl=version):
                found = parse_sandboxes(_read(runtime, version, "pods"), boot=0.0)
                self.assertTrue(found)
                for s in found:
                    self.assertTrue(s.id and s.name and s.namespace and s.pod_uid)
                    self.assertIn(s.state, ("ready", "notready"))
                    self.assertGreater(s.created, 1.5e9)  # seconds since 1970 with boot=0
                self.assertEqual([s.created for s in found], sorted(s.created for s in found))
                self.assertIn("kube-system", {s.namespace for s in found})

    def test_containers(self) -> None:
        for runtime, version, _ in RECORDED:
            with self.subTest(runtime=runtime, crictl=version):
                found = parse_containers(_read(runtime, version, "ps"), boot=0.0)
                sandboxes = {s.id for s in parse_sandboxes(_read(runtime, version, "pods"), boot=0.0)}
                self.assertTrue(found)
                for c in found:
                    self.assertTrue(c.id and c.name and c.image and c.pod_name and c.pod_uid)
                    self.assertIn(c.state, ("created", "running", "exited", "unknown"))
                    self.assertIn(c.sandbox_id, sandboxes)
                self.assertIn("running", {c.state for c in found})

    def test_the_same_runtime_gives_the_same_objects_in_each_version(self) -> None:
        for runtime in ("containerd-1.7", "containerd-2.3"):
            versions = [v for r, v, _ in RECORDED if r == runtime]
            with self.subTest(runtime=runtime):
                seen = [
                    {
                        (c.id, c.name, c.pod_uid, c.state, c.attempt)
                        for c in parse_containers(_read(runtime, v, "ps"), 0.0)
                    }
                    for v in versions
                ]
                self.assertTrue(all(s == seen[0] for s in seen), versions)

    def test_a_newer_field_is_none_in_an_older_version(self) -> None:
        old = parse_sandboxes(_read("containerd-1.7", "v1.11.0", "pods"), 0.0)
        new = parse_sandboxes(_read("containerd-1.7", "v1.37.0", "pods"), 0.0)
        self.assertTrue(all(s.runtime_handler is None for s in old))
        self.assertTrue(all(s.runtime_handler is not None for s in new))


class TestEncodings(unittest.TestCase):
    def test_states_as_names_without_prefix_and_as_numbers(self) -> None:
        out = (
            '{"containers": ['
            '{"id": "a", "state": "CONTAINER_EXITED", "createdAt": "2000000000"},'
            '{"id": "b", "state": "RUNNING", "createdAt": 3000000000},'
            '{"id": "c", "state": 2, "createdAt": "4000000000"}]}'
        )
        found = parse_containers(out, boot=1.0)
        self.assertEqual(
            [(c.id, c.state, c.created) for c in found],
            [("a", "exited", 1.0), ("b", "running", 2.0), ("c", "exited", 3.0)],
        )

    def test_an_empty_list(self) -> None:
        self.assertEqual(parse_sandboxes("{}", 0.0), [])
        self.assertEqual(parse_containers('{"containers": null}', 0.0), [])

    def test_output_that_is_not_json_raises(self) -> None:
        with self.assertRaisesRegex(KtestError, "crictl ps: the output is not JSON"):
            parse_containers("level=fatal msg=...", 0.0)

    def test_an_item_without_an_id_raises(self) -> None:
        with self.assertRaisesRegex(KtestError, "crictl pods: an item has no id"):
            parse_sandboxes('{"items": [{"state": "SANDBOX_READY"}]}', 0.0)


if __name__ == "__main__":
    unittest.main()
