"""A change returns a Handle with the old state. Nothing is undone unless the caller calls undo()."""

import pathlib
import subprocess
import tempfile
import threading
import time
from typing import Any, override

from _fake import SDKTestCase
from test_nodes import NODES

from ktest_api import Cancelled, JSONValue, KtestError, NodeGroup, Result, _current
from ktest_api._api import inverse_merge


class InverseMergeTest(SDKTestCase):

    def test_old_values_come_back_and_new_keys_go(self) -> None:
        old: JSONValue = {"metadata": {"labels": {"a": "1", "keep": "x"}}, "spec": {"replicas": 3}}
        patch: JSONValue = {"metadata": {"labels": {"a": "2", "new": "y"}}, "spec": {"replicas": 0}}
        self.assertEqual(inverse_merge(old, patch), {
            "metadata": {
                "labels": {
                    "a": "1",
                    "new": None
                }
            },
            "spec": {
                "replicas": 3
            }
        })

    def test_a_new_map_is_removed_key_by_key(self) -> None:
        self.assertEqual(inverse_merge({}, {"metadata": {"labels": {"a": "1"}}}), {"metadata": {"labels": {"a": None}}})

    def test_a_removed_value_comes_back(self) -> None:
        self.assertEqual(inverse_merge({"labels": {"a": "1"}}, {"labels": {"a": None}}), {"labels": {"a": "1"}})


class K8sHandleTest(SDKTestCase):

    def test_apply_undo_deletes_a_new_object_and_restores_an_old_one(self) -> None:
        old = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "b", "namespace": "n"}}
        self.answer("k8s_apply", [{"ref": {"name": "a"}, "old": None}, {"ref": {"name": "b"}, "old": old}])
        h = self.t.k8s.apply([{"kind": "ConfigMap"}, {"kind": "ConfigMap"}])
        self.assertNotIn("k8s_restore", self.methods())  # nothing is undone by itself
        h.undo()
        restores = [p for m, p in self.calls if m == "k8s_restore"]
        self.assertEqual(restores, [{"ref": {"name": "b"}, "old": old}, {"ref": {"name": "a"}, "old": None}])
        h.undo()  # a second undo does nothing
        self.assertEqual(len([m for m in self.methods() if m == "k8s_restore"]), 2)

    def test_apply_sends_the_manifest_as_it_is(self) -> None:
        self.answer("k8s_apply", [])
        self.t.k8s.apply({"kind": "Pod", "metadata": {"name": "p"}})
        self.assertEqual(self.calls[-1][1], {"manifest": '{"kind": "Pod", "metadata": {"name": "p"}}'})

    def test_label_undo_sets_the_old_values(self) -> None:
        self.answer("k8s_patch", {"metadata": {"labels": {"role": "old"}}})
        h = self.t.k8s.label("v1", "Node", "w1", {"role": "new", "extra": "x"})
        h.undo()
        self.assertEqual(self.calls[-1][1]["patch"], {"metadata": {"labels": {"role": "old", "extra": None}}})
        self.assertEqual(self.calls[-1][1]["type"], "merge")

    def test_cordon_returns_a_handle(self) -> None:
        self.answer("node_list", NODES)
        self.answer("k8s_patch", {"spec": {}})
        h = self.t.node("w1").cordon()
        self.assertEqual(self.calls[-1][1]["patch"], {"spec": {"unschedulable": True}})
        h.undo()
        self.assertEqual(self.calls[-1][1]["patch"], {"spec": {"unschedulable": None}})

    def test_a_json_patch_has_no_undo(self) -> None:
        self.answer("k8s_patch", {})
        h = self.t.k8s.patch("v1", "Node", "w1", [{"op": "remove", "path": "/x"}], type="json")
        with self.assertRaisesRegex(KtestError, "no undo"):
            h.undo()


class ReplaceFileTest(SDKTestCase):
    """The node is this machine: its commands run here with sh."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        self.answer("exec", _run_here)
        self.path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()), "conf")
        self.path.write_text("old\n", encoding="utf-8")
        self.node = self.t.node("w1")

    def test_undo_and_restore_file_bring_the_original_back(self) -> None:
        h = self.node.replace_file(str(self.path), b"new\n")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "new\n")
        self.assertTrue(all(p["sudo"] for m, p in self.calls if m == "exec"))  # it needs root
        h.undo()
        self.assertEqual(self.path.read_text(encoding="utf-8"), "old\n")
        self.node.replace_file(str(self.path), b"new\n")
        self.node.restore_file(str(self.path))  # a new process: the handle is gone
        self.assertEqual(self.path.read_text(encoding="utf-8"), "old\n")
        self.node.restore_file(str(self.path))  # no original: nothing to do
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["conf"])


class InterruptTest(SDKTestCase):

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        self.addCleanup(_current.attach, None)

    def slow(self, seconds: float) -> None:
        self.answer("exec", lambda **_: _sleep(seconds))

    def test_the_call_finishes_then_raises_one_time(self) -> None:
        self.slow(0.3)
        threading.Timer(0.1, _current.interrupt).start()
        with self.assertRaises(Cancelled):
            self.t.node("w1").run("x")
        self.assertEqual(self.methods().count("exec"), 1)  # the call ran to completion
        self.t.node("w1").run("again")  # later calls work

    def test_node_group_waits_for_each_thread_then_raises(self) -> None:
        self.slow(0.3)
        threading.Timer(0.1, _current.interrupt).start()
        with self.assertRaises(Cancelled):
            NodeGroup(self.t.nodes).run(_run_twice)
        self.assertEqual(self.methods().count("exec"), len(NODES))  # each first call finished, no second call
        self.t.node("w1").run("again")  # the main thread got its Cancelled: later calls work

    def test_in_call_is_true_only_inside_a_call(self) -> None:
        seen: list[bool] = []
        self.answer("exec", lambda **_: _record_in_call(seen))
        self.t.node("w1").run("x")
        self.assertEqual((seen, _current.in_call()), ([True], False))


def _run_here(cmd: str, stdin: str | None = None, **_: object) -> Result:
    """Run the command on this machine with sh."""
    done = subprocess.run(["sh", "-c", cmd], input=stdin or "", capture_output=True, text=True, check=False)
    return Result(done.returncode, done.stdout, done.stderr, 0.0)


def _sleep(seconds: float) -> Result:
    time.sleep(seconds)
    return Result(0, "", "", seconds)


def _run_twice(node: Any) -> None:
    node.run("x")  # runs to completion, then raises Cancelled in this thread
    node.run("never")


def _record_in_call(seen: list[bool]) -> Result:
    seen.append(_current.in_call())
    return Result(0, "", "", 0.0)
