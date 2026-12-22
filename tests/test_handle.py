"""A change returns a Handle with the old state. Nothing is undone unless the caller calls undo()."""

import pathlib
import subprocess
import tempfile
from typing import Any, override

from _fake import SDKTestCase
from test_nodes import NODES

from ktest_api import InvalidValue, NotFound, Result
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
        h = self.t.k8s.set_labels("v1", "Node", "w1", {"role": "new", "extra": "x"})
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

    def test_cordon_and_uncordon_of_a_node_in_that_state_change_nothing(self) -> None:
        self.answer("node_list", NODES)
        self.answer("k8s_get", {"spec": {"unschedulable": True}})
        self.t.k8s.cordon("w1").undo()
        self.answer("k8s_get", {"spec": {}})
        self.t.k8s.uncordon("w1").undo()
        self.assertEqual([m for m, _ in self.calls if m == "k8s_patch"], [])

    def test_scale_to_the_same_count_changes_nothing(self) -> None:
        self.answer("k8s_get", {"spec": {"replicas": 3}})
        self.t.k8s.scale("Deployment", "web", "n", 3).undo()
        self.assertEqual([m for m, _ in self.calls if m == "k8s_patch"], [])
        self.t.k8s.scale("Deployment", "web", "n", 2).undo()
        patches = [c["patch"] for m, c in self.calls if m == "k8s_patch"]
        self.assertEqual(patches, [{"spec": {"replicas": 2}}, {"spec": {"replicas": 3}}])

    def test_a_json_patch_is_refused_before_anything_is_sent(self) -> None:
        patch: Any = [{"op": "remove", "path": "/x"}]  # a JSON patch is a list: ty does not allow it
        with self.assertRaisesRegex(InvalidValue, "a JSON patch cannot be undone"):
            self.t.k8s.patch("v1", "Node", "w1", patch, type="json")
        self.assertEqual([m for m, _ in self.calls if m.startswith("k8s_")], [])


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

    def test_a_path_with_a_single_quote(self) -> None:
        path = self.path.parent / "it's a conf"
        path.write_text("old\n", encoding="utf-8")
        h = self.node.replace_file(str(path), b"new\n")
        self.assertEqual(path.read_text(encoding="utf-8"), "new\n")
        h.undo()
        self.assertEqual(path.read_text(encoding="utf-8"), "old\n")
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["conf", "it's a conf"])

    def test_a_missing_path_raises_not_found(self) -> None:
        missing = self.path.parent / "nosuch"
        with self.assertRaisesRegex(NotFound, "nosuch does not exist"):
            self.node.replace_file(str(missing), b"new\n")
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["conf"])

    def test_a_bad_mode_runs_nothing(self) -> None:
        for mode in ("rw-r--r--", "0999", "644; id", ""):
            with self.assertRaises(InvalidValue):
                self.node.replace_file(str(self.path), b"new\n", mode=mode)
        self.assertEqual([m for m, _ in self.calls if m == "exec"], [])
        self.assertEqual(self.path.read_text(encoding="utf-8"), "old\n")


def _run_here(cmd: str | list[str], stdin: str | bytes | None = None, **_: object) -> Result:
    """Run the command on this machine: a list as it is, a str with sh."""
    done = subprocess.run(
        cmd if isinstance(cmd, list) else ["sh", "-c", cmd],
        input=stdin.encode() if isinstance(stdin, str) else stdin or b"",
        capture_output=True,
        check=False,
    )
    return Result(done.returncode, done.stdout.decode(), done.stderr.decode(), 0.0)
