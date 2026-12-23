"""Tests for node.cri. The tests read recorded crictl output of v1.11 to v1.37, on containerd 1.7 and 2.3."""

import json
import pathlib
import unittest
from collections.abc import Callable
from unittest import mock

from _fake import Fake, fake_platform

from ktest_api import Error, JSONError, Pod, Result
from ktest_api._inventory import Node as SiteNode
from ktest_api.cri import (
    exec_status,
    merge_logs,
    parse_containers,
    parse_images,
    parse_inspect,
    parse_sandboxes,
    parse_stats,
    parse_status,
    parse_version,
)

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

    def test_version_of_a_dev_build(self) -> None:
        # The real output of a dev build of crictl, then of `crictl version`.
        out = (
            "crictl version unknown\n"
            "Version:  0.1.0\nRuntimeName:  containerd\nRuntimeVersion:  v2.3.4\nRuntimeApiVersion:  v1\n"
        )
        got = parse_version(out)
        self.assertEqual(got.crictl, "unknown")
        self.assertEqual(got.runtime_version, "v2.3.4")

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

    def test_status(self) -> None:
        for runtime, version, _ in RECORDED:
            with self.subTest(runtime=runtime, crictl=version):
                st = parse_status(_read(runtime, version, "inspect"), boot=0.0, raw=True)
                self.assertEqual((st.state, st.exit_code, st.finished), ("running", 0, None))
                assert st.created is not None and st.started is not None
                self.assertGreater(st.started, st.created)
                self.assertGreater(st.created, 1.5e9)
                self.assertIn("info", st.raw or {})

    def test_inspect(self) -> None:
        for runtime, version, _ in RECORDED:
            with self.subTest(runtime=runtime, crictl=version):
                found = parse_inspect(_read(runtime, version, "inspect"), sandbox=False)
                self.assertEqual(found.state, "running")
                self.assertIsNotNone(found.pid)
                self.assertTrue(found.id)

    def test_images(self) -> None:
        for runtime, version, _ in RECORDED:
            with self.subTest(runtime=runtime, crictl=version):
                found = parse_images(_read(runtime, version, "images"))
                self.assertTrue(found)
                self.assertTrue(all(i.id.startswith("sha256:") and i.size > 0 for i in found))
                self.assertTrue(any(t.startswith("registry.k8s.io/") for i in found for t in i.tags))

    def test_stats(self) -> None:
        for runtime, version, _ in RECORDED:
            with self.subTest(runtime=runtime, crictl=version):
                found = parse_stats(_read(runtime, version, "stats"), raw=True)
                self.assertTrue(found and all(s.container_id for s in found))
                self.assertTrue(all(s.writable_layer_bytes is not None for s in found))
                # A null CPU value of the runtime gives None, not 0; a value gives the number.
                for st in found:
                    cpu = (st.raw or {}).get("cpu")
                    self.assertEqual(st.cpu_ns is None, not isinstance(cpu, dict))
                self.assertTrue(any(st.cpu_ns for st in found))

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

    def test_exec_status(self) -> None:
        old = 'oops\nlevel=fatal msg="execing command in container failed: command terminated with exit code 3"\n'
        new = 'oops\nlevel=error msg="execing command in container 286a: command terminated with exit code 3"\n'
        self.assertEqual(exec_status(old), (3, "oops\n"))
        self.assertEqual(exec_status(new), (3, "oops\n"))
        self.assertEqual(exec_status('level=error msg="...: command terminated with exit code 1"'), (1, ""))
        missing = 'level=fatal msg="execing command in container: rpc error: code = NotFound desc = not found"\n'
        self.assertEqual(exec_status(missing), (None, missing))

    def test_merge_logs_puts_the_two_streams_in_time_order(self) -> None:
        stdout = "2026-12-20T10:00:00.5Z one\n2026-12-20T10:00:02Z three\n"
        stderr = "WARN no config\n2026-12-20T11:00:00.75+01:00 two\n2026-12-20T10:00:02.000000001Z four"
        self.assertEqual(merge_logs(stdout, stderr), "WARN no config\none\ntwo\nthree\nfour")
        self.assertEqual(merge_logs("", ""), "")

    def test_runtime_uid_of_a_static_pod(self) -> None:
        mirror = Pod.from_raw(
            {"metadata": {"name": "a", "uid": "1c8b", "annotations": {"kubernetes.io/config.mirror": "43c5"}}}
        )
        plain = Pod.from_raw({"metadata": {"name": "b", "uid": "9f00"}})
        self.assertEqual((mirror.runtime_uid, plain.runtime_uid), ("43c5", "9f00"))

    def test_the_ips_of_a_pod(self) -> None:
        dual = Pod.from_raw(
            {
                "metadata": {"name": "a"},
                "status": {"podIP": "10.244.1.7", "podIPs": [{"ip": "10.244.1.7"}, {"ip": "fd00::7"}]},
            }
        )
        self.assertEqual(dual.ips, ["10.244.1.7", "fd00::7"])
        self.assertEqual(Pod.from_raw({"metadata": {"name": "a"}, "status": {"phase": "Pending"}}).ips, [])  # no IP yet

    def test_an_empty_list(self) -> None:
        self.assertEqual(parse_sandboxes('{"items": []}', 0.0), [])
        self.assertEqual(parse_containers('{"containers": null}', 0.0), [])

    def test_output_that_is_not_json_raises(self) -> None:
        with self.assertRaisesRegex(Error, "crictl ps: the output is not JSON"):
            parse_containers("level=fatal msg=...", 0.0)

    def test_an_item_without_an_id_raises(self) -> None:
        with self.assertRaisesRegex(Error, "crictl pods: an item has no id"):
            parse_sandboxes('{"items": [{"state": "SANDBOX_READY"}]}', 0.0)


if __name__ == "__main__":
    unittest.main()


def _one(key: str, **fields: object) -> str:
    """A crictl list output with one item: a valid item with the fields changed."""
    item: dict[str, object] = {"id": "a", "state": 1, "createdAt": "1797206804235968330", "metadata": {}, **fields}
    return json.dumps({key: [item]})


_RUNTIME = "RuntimeName: a\nRuntimeVersion: b\nRuntimeApiVersion: v1\n"  # the output of `crictl version`

# Output of a wrong form for each parser. Each one raises JSONError. The old parsers gave [], 0, "", None,
# "unknown" or "vgarbage" for it.
WRONG_FORM: list[tuple[str, Callable[[], object]]] = [
    ("pods empty", lambda: parse_sandboxes("", 0.0)),
    ("pods {}", lambda: parse_sandboxes("{}", 0.0)),
    ("pods no items", lambda: parse_sandboxes('{"foo": 1}', 0.0)),
    ("pods item str", lambda: parse_sandboxes('{"items": ["x"]}', 0.0)),
    ("pods attempt", lambda: parse_sandboxes(_one("items", metadata={"attempt": "abc"}), 0.0)),
    ("pods state None", lambda: parse_sandboxes(_one("items", state=None), 0.0)),
    ("pods state 7", lambda: parse_sandboxes(_one("items", state=7), 0.0)),
    ("pods created", lambda: parse_sandboxes(_one("items", createdAt="yesterday"), 0.0)),
    ("pods name", lambda: parse_sandboxes(_one("items", metadata={"name": 5}), 0.0)),
    ("pods labels", lambda: parse_sandboxes(_one("items", labels="a=b"), 0.0)),
    ("pods handler", lambda: parse_sandboxes(_one("items", runtimeHandler=5), 0.0)),
    ("ps {}", lambda: parse_containers("{}", 0.0)),
    ("ps state", lambda: parse_containers(_one("containers", state="CONTAINER_BROKEN"), 0.0)),
    ("ps image", lambda: parse_containers(_one("containers", image="nginx"), 0.0)),
    ("images {}", lambda: parse_images("{}")),
    ("images size", lambda: parse_images(_one("images", size="big"))),
    ("images pinned", lambda: parse_images(_one("images", pinned="yes"))),
    ("images tags", lambda: parse_images(_one("images", repoTags="nginx"))),
    ("stats {}", lambda: parse_stats("{}")),
    (
        "stats value",
        lambda: parse_stats(_one("stats", attributes={"id": "a"}, cpu={"usageCoreNanoSeconds": {"value": "x"}})),
    ),
    ("stats no id", lambda: parse_stats(_one("stats", attributes=None))),
    ("inspect exit code", lambda: parse_status('{"status": {"id": "a", "state": 2, "exitCode": "x"}}', 0.0)),
    ("inspect time", lambda: parse_status('{"status": {"id": "a", "state": 2, "startedAt": "garbage"}}', 0.0)),
    ("inspect state", lambda: parse_status('{"status": {"id": "a"}}', 0.0)),
    ("inspect message", lambda: parse_status('{"status": {"id": "a", "state": 2, "message": 5}}', 0.0)),
    ("inspect pid", lambda: parse_inspect('{"status": {"id": "a", "state": 1}, "info": {"pid": "42"}}', False)),
    ("inspect status", lambda: parse_inspect('{"status": "x"}', False)),
    ("version garbage", lambda: parse_version("garbage")),
    ("version empty", lambda: parse_version("")),
    ("version no word", lambda: parse_version("crictl version\n" + _RUNTIME)),
    ("version two words", lambda: parse_version("crictl version 1 2\n" + _RUNTIME)),
    ("version fields", lambda: parse_version("crictl version v1.37.0\n")),
]


class TestWrongForm(unittest.TestCase):
    def test_output_of_a_wrong_form_raises_json_error(self) -> None:
        for name, call in WRONG_FORM:
            with self.subTest(name), self.assertRaises(JSONError):
                call()

    def test_real_empty_answers(self) -> None:
        self.assertEqual(parse_images('{"images": []}'), [])
        self.assertEqual(parse_stats('{"stats": null}'), [])
        unset = parse_status('{"status": {"id": "a", "state": 0, "finishedAt": "0001-01-01T00:00:00Z"}}', 0.0)
        self.assertEqual((unset.state, unset.finished, unset.exit_code), ("created", None, 0))
        self.assertIsNone(parse_inspect('{"status": {"id": "a", "state": 2}, "info": {"pid": 0}}', False).pid)


class TestStopTimeout(unittest.TestCase):
    def test_stop_and_remove_give_node_run_enough_timeout_for_grace(self) -> None:
        fake = Fake()
        fake.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
        node = fake_platform(fake).node("w1")
        assert node is not None
        seen: list[tuple[list[str], object]] = []

        def fake_run(cmd: list[str], *, timeout: object = 60, **_: object) -> Result:
            seen.append((cmd, timeout))
            return Result(0, "", "", 0.0)

        with mock.patch.object(node, "run", side_effect=fake_run):
            node.cri.stop("abc", grace=10)
            node.cri.stop("abc", grace=90)
            node.cri.remove("abc", grace="2m")
        self.assertEqual(
            seen,
            [
                (["crictl", "stop", "--timeout", "10", "abc"], 60),
                (["crictl", "stop", "--timeout", "90", "abc"], 120),
                (["crictl", "stop", "--timeout", "120", "abc"], 150),
                (["crictl", "rm", "abc"], 60),
            ],
        )
