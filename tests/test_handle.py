"""A change returns a Handle with the old state. Nothing is undone unless the caller calls undo()."""

import pathlib
import subprocess
import tempfile
from typing import Any, override

from _fake import SDKTestCase
from test_nodes import NODES

from ktest_api import Error, NotFound, Result
from ktest_api.kubernetes import inverse_merge


class InverseMergeTest(SDKTestCase):
    def test_old_values_come_back_and_new_keys_go(self) -> None:
        old: Any = {"metadata": {"labels": {"a": "1", "keep": "x"}}, "spec": {"replicas": 3}}
        patch: Any = {"metadata": {"labels": {"a": "2", "new": "y"}}, "spec": {"replicas": 0}}
        self.assertEqual(
            inverse_merge(old, patch), {"metadata": {"labels": {"a": "1", "new": None}}, "spec": {"replicas": 3}}
        )

    def test_a_new_map_is_removed_key_by_key(self) -> None:
        self.assertEqual(inverse_merge({}, {"metadata": {"labels": {"a": "1"}}}), {"metadata": {"labels": {"a": None}}})

    def test_a_removed_value_comes_back(self) -> None:
        self.assertEqual(inverse_merge({"labels": {"a": "1"}}, {"labels": {"a": None}}), {"labels": {"a": "1"}})


class K8sHandleTest(SDKTestCase):
    def test_apply_undo_deletes_a_new_object_and_restores_an_old_one(self) -> None:
        old = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "b", "namespace": "n"}}
        self.answer("k8s_get", lambda name, **_: old if name == "b" else None)
        a = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "a", "namespace": "n"}}
        h = self.t.k8s.apply([a, {**old, "data": {"k": "v"}}])
        applied = len(self.calls)
        h.undo()
        undo = self.calls[applied:]
        self.assertEqual([m for m, _ in undo], ["k8s_apply", "k8s_delete"])  # the last object first
        self.assertEqual(undo[0][1]["obj"]["metadata"]["name"], "b")
        self.assertEqual((undo[1][1]["name"], undo[1][1]["namespace"]), ("a", "n"))
        h.undo()  # a second undo does nothing
        self.assertEqual(len(self.calls), applied + 2)

    def test_apply_sends_the_manifest_as_it_is(self) -> None:
        pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "p"}}
        self.t.k8s.apply(pod)
        self.assertEqual(self.calls[-1], ("k8s_apply", {"obj": pod}))

    def test_label_undo_sets_the_old_values(self) -> None:
        self.answer("k8s_get", {"metadata": {"labels": {"role": "old"}}})
        h = self.t.k8s.label("v1", "Node", "w1", {"role": "new", "extra": "x"})
        h.undo()
        self.assertEqual(self.calls[-1][1]["patch"], {"metadata": {"labels": {"role": "old", "extra": None}}})
        self.assertEqual(self.calls[-1][1]["type"], "merge")

    def test_cordon_returns_a_handle(self) -> None:
        self.answer("node_list", NODES)
        self.answer("k8s_get", {"spec": {}})
        h = self.t.k8s.cordon("w1")
        self.assertEqual(self.calls[-1][1]["patch"], {"spec": {"unschedulable": True}})
        h.undo()
        self.assertEqual(self.calls[-1][1]["patch"], {"spec": {"unschedulable": None}})

    def test_a_json_patch_has_no_undo(self) -> None:
        self.answer("k8s_get", {"spec": {}})
        self.answer("k8s_patch", {})
        h = self.t.k8s.patch("v1", "Node", "w1", [{"op": "remove", "path": "/x"}], type="json")
        with self.assertRaisesRegex(Error, "no undo"):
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
        self.node = self.node_named("w1")

    def test_undo_and_restore_file_bring_the_original_back(self) -> None:
        h = self.node.replace_file(str(self.path), b"new\n")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "new\n")
        self.assertTrue(all(p["sudo"] for m, p in self.calls if m == "exec"))  # it needs root
        h.undo()
        self.assertEqual(self.path.read_text(encoding="utf-8"), "old\n")
        self.node.replace_file(str(self.path), b"new\n")
        self.node.restore_file(str(self.path))  # a new process: the handle is gone
        self.assertEqual(self.path.read_text(encoding="utf-8"), "old\n")
        with self.assertRaisesRegex(NotFound, "no original"):
            self.node.restore_file(str(self.path))
        self.node.restore_file(str(self.path), ignore_not_found=True)  # no original: nothing to do
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["conf"])


def _run_here(cmd: str | list[str], stdin: str | None = None, **_: object) -> Result:
    """Run the command on this machine with sh."""
    done = subprocess.run(
        cmd if isinstance(cmd, list) else ["sh", "-c", cmd],
        input=stdin or "",
        capture_output=True,
        text=True,
        check=False,
    )
    return Result(done.returncode, done.stdout, done.stderr, 0.0)
