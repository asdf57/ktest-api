"""The bounds that the caller gives to the API server and to journalctl: list(limit=), pods(limit=),
nodes(limit=), events(limit=), logs(max_bytes=) and journal.entries(tail=). The node or the API applies
them, so less data comes back."""

import dataclasses
import inspect
import json
import os
import tempfile
import unittest
from collections.abc import Callable, Iterator
from typing import Any, override
from unittest import mock

import httpx
import public_calls
import pytest
from _fake import Fake, fake_platform
from fake.cluster import Cluster
from test_concourse import event, stream
from test_contract import DISCOVERY, fixture_kubeconfig  # noqa: F401 (pytest finds the fixture by its name)

from ktest_api import InvalidValue, Items, Kubernetes, Limits, LogText, Node, Platform, Result
from ktest_api._inventory import Node as SiteNode
from ktest_api._kube import Client as KubeClient
from ktest_api.concourse import Concourse, LogLines
from ktest_api.shields import Shields


class BoundsTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))
        self.k8s = Kubernetes(self.cluster.config()["kubeconfig"])

    def test_list_sends_the_limit(self) -> None:
        self.k8s.list("v1", "Pod", "n", limit=5)
        self.k8s.list("v1", "Pod", "n")
        calls = [path for _, path in self.cluster.api_calls() if "/pods" in path]
        self.assertEqual(calls, ["/api/v1/namespaces/n/pods?limit=5", "/api/v1/namespaces/n/pods"])

    def test_a_selector_with_a_lone_surrogate_is_refused(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "surrogate"):
            self.k8s.list("v1", "Pod", "n", label_selector="a=\ud800")
        with self.assertRaisesRegex(InvalidValue, "surrogate"):
            self.k8s.list("v1", "Pod", "n", field_selector="x=\ud800")

    def test_pods_nodes_and_events_send_the_limit(self) -> None:
        self.k8s.pods("n", limit=2)
        self.k8s.nodes(limit=3)
        self.k8s.events("n", limit=4)
        calls = [path for _, path in self.cluster.api_calls() if "limit=" in path]
        self.assertEqual(
            calls,
            ["/api/v1/namespaces/n/pods?limit=2", "/api/v1/nodes?limit=3", "/api/v1/namespaces/n/events?limit=4"],
        )

    def test_logs_sends_max_bytes(self) -> None:
        self.k8s.logs("n", "p", tail=10, max_bytes=1024)
        calls = [path for _, path in self.cluster.api_calls() if "/log" in path]
        self.assertEqual(calls, ["/api/v1/namespaces/n/pods/p/log?tailLines=10&limitBytes=1025"])

    def test_a_continue_token_tells_truncated(self) -> None:
        self.cluster.api.pods = ["a", "b", "c"]
        cut = self.k8s.pods("n", limit=2)
        self.assertEqual(([p.name for p in cut], cut.truncated), (["a", "b"], True))
        self.assertFalse(self.k8s.pods("n", limit=3).truncated)
        self.assertFalse(self.k8s.pods("n").truncated)
        self.assertTrue(self.k8s.list("v1", "Pod", "n", limit=1).truncated)
        self.assertFalse(self.k8s.running_pods("n").truncated)
        self.assertTrue(self.k8s.running_pods("n", limit=2).truncated)
        self.assertTrue(self.k8s.workloads("Deployment", "n", limit=1).truncated is False)

    def test_one_byte_more_tells_a_cut_log(self) -> None:
        self.cluster.api.log = "0123456789"
        self.assertEqual(self.k8s.logs("n", "p", max_bytes=4), LogText("0123", True))
        self.assertEqual(self.k8s.logs("n", "p", max_bytes=10), LogText("0123456789", False))
        self.assertEqual(self.k8s.logs("n", "p"), LogText("0123456789", False))

    def test_a_limit_less_than_1_is_refused(self) -> None:
        with self.assertRaises(InvalidValue):
            self.k8s.list("v1", "Pod", "n", limit=0)
        with self.assertRaises(InvalidValue):
            self.k8s.logs("n", "p", max_bytes=0)
        with self.assertRaises(InvalidValue):
            self.k8s.logs("n", "p", tail=0)
        with self.assertRaises(InvalidValue):
            self.k8s.pods(limit=0)
        with self.assertRaises(InvalidValue):
            self.k8s.nodes(limit=0)
        with self.assertRaises(InvalidValue):
            self.k8s.events(limit=-1)
        with Platform(**self.cluster.config()) as p:
            node = p.node("a")
            assert node is not None
            with self.assertRaises(InvalidValue):
                node.journal.entries(tail=0)
            with self.assertRaises(InvalidValue):
                node.journal.kernel_problems(tail=0)
        self.assertNotIn("/pods", " ".join(path for _, path in self.cluster.api_calls()))


if __name__ == "__main__":
    unittest.main()


# --- C8: limit and max_bytes set truncated exactly; tail never sets it ----------------------------------------
#
# Each case reads a source of SIZE items (limit) or SIZE bytes (max_bytes). limit=SIZE gives truncated=False,
# limit=SIZE-1 gives truncated=True. The real code of each method runs; only the transport is a fake.

SIZE = 3
STAMPED = "".join(f"2026-12-21T10:00:0{i}.000000000Z line{i}\n" for i in range(SIZE))  # 3 lines with times
FILE = "abc"  # a file of SIZE bytes
BUILD_JSON = {"id": 1, "team_name": "main", "name": "1", "status": "succeeded", "job_name": "j", "pipeline_name": "p"}
BUILD_LOG = event("ab\n")  # a log of SIZE bytes: 2 bytes and the line end


def list_send(total: int, path: str, query: dict[str, str] | None) -> tuple[int, bytes]:
    """The answer of a fake API server with `total` objects of each kind: a list applies the limit and sends
    a continue token if it has more objects, and a log applies limitBytes and tailLines to STAMPED. Raises
    nothing."""
    query = query or {}
    if path == "/api/v1" or (path.startswith("/apis/") and path.count("/") == 3):
        return 200, DISCOVERY
    if path.endswith("/log"):
        lines = STAMPED.splitlines(keepends=True)
        text = "".join(lines[-int(query["tailLines"]) :] if "tailLines" in query else lines).encode()
        return 200, text[: int(query["limitBytes"])] if "limitBytes" in query else text
    limit = int(query.get("limit", total))
    items = [{"kind": "Deployment", "metadata": {"name": f"o{i}", "namespace": "n"}} for i in range(min(total, limit))]
    return 200, json.dumps({"items": items, "metadata": {"continue": "c" if total > limit else ""}}).encode()


def crictl_answer(cmd: list[str], **_: Any) -> Result:
    """The answer of a fake crictl logs and a fake head: --tail, --limit-bytes and head -c apply to STAMPED and
    FILE. Raises nothing."""
    if cmd[0] == "head":
        return Result(0, FILE[: int(cmd[2])], "", 0.0)
    if cmd[0] == "cat":
        return Result(0, FILE, "", 0.0)
    lines = STAMPED.splitlines(keepends=True)
    text = "".join(lines[-int(cmd[cmd.index("--tail") + 1]) :] if "--tail" in cmd else lines)
    return Result(0, text[: int(cmd[cmd.index("--limit-bytes") + 1])] if "--limit-bytes" in cmd else text, "", 0.0)


def concourse_answer(request: httpx.Request) -> httpx.Response:
    """The answer of a fake Concourse: a token, a job with SIZE builds (it applies ?limit), and the events of
    a build with BUILD_LOG. Raises nothing."""
    path = request.url.path
    if path.endswith("/sky/issuer/token"):
        return httpx.Response(200, json={"access_token": "t"})
    if path.endswith("/events"):
        return httpx.Response(200, content=(BUILD_LOG + "event: end\ndata: \n\n").encode())
    if path.endswith("/builds"):
        limit = int(request.url.params.get("limit", SIZE))
        return httpx.Response(200, json=[dict(BUILD_JSON, id=i + 1) for i in range(min(SIZE, limit))])
    return httpx.Response(200, json=BUILD_JSON)


def read_all(found: Any) -> Any:
    """Read a LogLines to its end, so that its truncated is valid. Returns the object. Raises nothing."""
    if isinstance(found, LogLines):
        list(found)
    return found


@dataclasses.dataclass
class Site:
    fake: Fake
    platform: Platform
    node: Node
    k8s: Kubernetes


@pytest.fixture(name="bounds")
def fixture_bounds(kubeconfig: str) -> Iterator[Site]:
    fake = Fake()
    fake.answers["exec"] = crictl_answer
    fake.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
    transport = httpx.MockTransport(concourse_answer)
    with (
        mock.patch.object(
            KubeClient, "_send", lambda _client, _deadline, _method, path, query=None, *_a: list_send(SIZE, path, query)
        ),
        mock.patch("ktest_api._http.client", lambda *_a, **_k: httpx.Client(transport=transport)),
    ):
        k8s = Kubernetes(kubeconfig)
        platform = fake_platform(fake, Limits())
        node = platform.node("w1")
        assert node is not None
        yield Site(fake, platform, node, k8s)


CI = "http://ci.test"
CUT_CASES: dict[str, Callable[[Site, int | None], Any]] = {
    "Kubernetes.list.limit": lambda s, n: s.k8s.list("apps/v1", "Deployment", "n", limit=n),
    "Kubernetes.pods.limit": lambda s, n: s.k8s.pods("n", limit=n),
    "Kubernetes.running_pods.limit": lambda s, n: s.k8s.running_pods("n", limit=n),
    "Kubernetes.nodes.limit": lambda s, n: s.k8s.nodes(limit=n),
    "Kubernetes.workloads.limit": lambda s, n: s.k8s.workloads("Deployment", "n", limit=n),
    "Kubernetes.events.limit": lambda s, n: s.k8s.events("n", limit=n),
    "Shields.shields.limit": lambda s, n: Shields(s.k8s).shields("n", limit=n),
    "Shields.pods.limit": lambda s, n: Shields(s.k8s).pods(limit=n),
    "Concourse.builds.limit": lambda s, n: Concourse(CI, "u", "p").builds("p", "j", limit=n),
    "Kubernetes.logs.max_bytes": lambda s, n: s.k8s.logs("n", "p", max_bytes=n),
    "Kubernetes.log_lines.max_bytes": lambda s, n: s.k8s.log_lines("n", "p", max_bytes=n),
    "Cri.logs.max_bytes": lambda s, n: s.node.cri.logs("c1", max_bytes=n),
    "Cri.log_lines.max_bytes": lambda s, n: s.node.cri.log_lines("c1", max_bytes=n),
    "Node.file.max_bytes": lambda s, n: s.node.file("/etc/hosts", max_bytes=n),
    "Concourse.build_log_lines.max_bytes": lambda s, n: Concourse(CI, "u", "p").build_log_lines(
        "p", "j", 1, max_bytes=n
    ),
    "LogLines().max_bytes": lambda s, n: LogLines(stream(BUILD_LOG), 5, max_bytes=n),
}

# The size of the source of a case, if it is not SIZE: the bytes of the log with its times, or of its text.
SOURCE_SIZE = {
    "Kubernetes.logs.max_bytes": len(STAMPED),
    "Kubernetes.log_lines.max_bytes": len(STAMPED),
    "Cri.log_lines.max_bytes": len(STAMPED),
    "Cri.logs.max_bytes": len("".join(f"line{i}\n" for i in range(SIZE))),  # crictl times do not count
}

# The parameters named limit that are not a count, and why.
NOT_A_COUNT = {"Ansible.play.limit": "the --limit host pattern of ansible-playbook, not a count of items"}


def size_params() -> list[str]:
    """Each "name.param" of a public method or constructor with a parameter named limit or max_bytes. Raises
    nothing."""
    names = public_calls.public_names() + public_calls.constructors()
    return [f"{n}.{p.name}" for n in names for p in public_calls.parameters(n) if p.name in ("limit", "max_bytes")]


def test_each_limit_and_max_bytes_has_a_cut_case() -> None:
    assert sorted(set(size_params()) - set(CUT_CASES) - set(NOT_A_COUNT)) == [], "add a case to CUT_CASES"
    assert sorted((set(CUT_CASES) | set(NOT_A_COUNT)) - set(size_params())) == []


@pytest.mark.parametrize("key", sorted(CUT_CASES))
def test_one_more_item_or_byte_sets_truncated(key: str, bounds: Site) -> None:
    size = SOURCE_SIZE.get(key, SIZE)
    whole = read_all(CUT_CASES[key](bounds, size))
    assert whole is not None and whole.truncated is False, f"{key}: a source of exactly the limit: {whole!r}"
    cut = read_all(CUT_CASES[key](bounds, size - 1))
    assert cut is not None and cut.truncated is True, f"{key}: a source of one more than the limit: {cut!r}"
    assert read_all(CUT_CASES[key](bounds, None)).truncated is False, f"{key}: no limit"


# Each method with tail: tail=1 on a source of SIZE lines.
TAIL_CASES: dict[str, Callable[[Site], Any]] = {
    "Kubernetes.logs": lambda s: s.k8s.logs("n", "p", tail=1),
    "Kubernetes.log_lines": lambda s: s.k8s.log_lines("n", "p", tail=1),
    "Cri.logs": lambda s: s.node.cri.logs("c1", tail=1),
    "Cri.log_lines": lambda s: s.node.cri.log_lines("c1", tail=1),
}

# The methods with tail whose result has no truncated, and why.
NO_TRUNCATED = {
    "NodeJournal.entries": "a Journal has no truncated: tail selects the newest entries",
    "NodeJournal.kernel_problems": "a Journal has no truncated: tail selects the newest entries",
    "Concourse.build_log_tail": "it gives a plain list of the last lines",
}


def test_each_tail_has_a_case() -> None:
    names = public_calls.public_names()
    found = {n for n in names if any(p.name == "tail" for p in public_calls.parameters(n))}
    assert sorted(found - set(TAIL_CASES) - set(NO_TRUNCATED)) == [], "add a case to TAIL_CASES"
    assert sorted((set(TAIL_CASES) | set(NO_TRUNCATED)) - found) == []
    for name in NO_TRUNCATED:
        returns = str(inspect.signature(public_calls.function(name)).return_annotation)
        assert "Items" not in returns and "LogText" not in returns, f"{name} has a truncated: add a case"


@pytest.mark.parametrize("name", sorted(TAIL_CASES))
def test_tail_never_sets_truncated(name: str, bounds: Site) -> None:
    found = TAIL_CASES[name](bounds)
    assert found is not None and found.truncated is False, f"{name}(tail=1): {found!r}"
    assert len(found if isinstance(found, Items) else found.text.splitlines()) == 1
