"""The Kubernetes client below the fakes: its errors keep the code and the reason of the API, and a
delete that waits too long raises WaitTimeout."""

import time
from typing import Any
from unittest import mock

import pytest
from _fake import SDKTestCase

from ktest_api import Items, JSONError, KubeNotFound, Limits, StatusError, Unreachable, WaitTimeout
from ktest_api._inventory import Node as SiteNode
from ktest_api._kube import Client, ListOptions, Ref, _Mapping, _status_error, has_more, pod_state
from ktest_api._proc import Deadline

REF = Ref("v1", "Pod", "x", "n")
PODS = _Mapping("/api/v1", "pods", True)


def client() -> Client:
    """A client with no kubeconfig: the tests replace its requests."""
    c = Client.__new__(Client)
    c.limits = Limits()
    return c


def test_an_api_error_keeps_its_code_and_reason() -> None:
    c = client()
    with (
        mock.patch.object(Client, "_mapping", return_value=PODS),
        mock.patch.object(Client, "request", side_effect=StatusError(403, "Forbidden", "pods is forbidden")),
        pytest.raises(StatusError) as caught,
    ):
        c.get(Deadline(), REF)
    assert (caught.value.code, caught.value.reason) == (403, "Forbidden")
    assert str(caught.value) == "get Pod/n/x: pods is forbidden"
    assert isinstance(caught.value.__cause__, StatusError)


def test_a_404_is_kube_not_found() -> None:
    assert isinstance(_status_error(404, b'{"kind": "Status", "reason": "NotFound", "message": "no"}'), KubeNotFound)
    c = client()
    with (
        mock.patch.object(Client, "_mapping", return_value=PODS),
        mock.patch.object(Client, "request", side_effect=_status_error(404, b"")),
        pytest.raises(KubeNotFound) as caught,
    ):
        c.delete(Deadline(), REF, 0)
    assert caught.value.code == 404
    assert str(caught.value).startswith("delete Pod/n/x: ")


def test_no_answer_is_unreachable() -> None:
    c = client()
    with (
        mock.patch.object(Client, "_mapping", return_value=PODS),
        mock.patch.object(Client, "request", side_effect=Unreachable("connection refused")),
        pytest.raises(Unreachable, match="list Pod: connection refused"),
    ):
        c.list(Deadline(), mock.Mock(api_version="v1", kind="Pod", all_namespaces=True))


def test_a_delete_that_waits_too_long_raises_wait_timeout() -> None:
    c = client()
    with (
        mock.patch.object(Client, "_mapping", return_value=PODS),
        mock.patch.object(Client, "request", return_value=None),
        mock.patch.object(Client, "get", return_value={"metadata": {"name": "x"}}),
        pytest.raises(WaitTimeout, match="delete Pod/n/x: gone not reached"),
    ):
        c.delete(Deadline(), REF, 0.01)


def test_has_more_reads_continue_and_remaining_item_count() -> None:
    assert has_more({"metadata": {"continue": "x"}})
    assert has_more({"metadata": {"remainingItemCount": 3}})
    assert not has_more({"metadata": {"continue": "", "remainingItemCount": 0}})
    assert not has_more({})
    with pytest.raises(JSONError):
        has_more({"metadata": {"remainingItemCount": "many"}})


def test_items_is_a_list_with_truncated() -> None:
    items = Items([1, 2], truncated=True)
    assert items == [1, 2] and items.truncated
    assert not Items().truncated


class PodStateTest(SDKTestCase):
    def test_a_pod_of_a_wrong_form_raises_json_error(self) -> None:
        bad: list[Any] = [
            "x",
            {"status": {"containerStatuses": ["x"]}},
            {"status": {"containerStatuses": [{"state": "running"}]}},
            {"status": {"phase": "Running", "conditions": "Ready"}},
            {"metadata": ["x"]},
        ]
        for pod in bad:
            with self.subTest(pod=pod), self.assertRaises(JSONError):
                pod_state(pod)

    def test_pods_settled_puts_the_json_error_in_the_state(self) -> None:
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])
        self.answer("k8s_list", [{"metadata": {"name": "p"}, "status": {"containerStatuses": [None, "x"]}}])
        res = self.t.wait.pods_settled("w1", timeout=0.05, interval=0.01, check=False)
        self.assertFalse(res.ok)
        self.assertIn("is not an object", res.state["error"])


def test_health_takes_each_2xx_code_as_healthy() -> None:
    c = client()
    for code, healthy in ((200, True), (204, True), (299, True), (500, False)):
        with mock.patch.object(Client, "_send", return_value=(code, b"[+]ping ok\n")):
            assert c.health(Deadline(), "livez") == (healthy, "[+]ping ok\n")
    for code in (301, 403, 503):
        with mock.patch.object(Client, "_send", return_value=(code, b"")), pytest.raises(StatusError):
            c.health(Deadline(), "readyz")


def test_delete_wait_caps_get_and_sleep_to_wait() -> None:
    c = client()
    seen: list[float | None] = []

    def fake_get(deadline: Deadline, _ref: Ref) -> dict[str, Any]:
        seen.append(deadline.remaining())
        return {"metadata": {"name": "a"}}

    start = time.monotonic()
    with (
        mock.patch.object(Client, "_mapping", return_value=PODS),
        mock.patch.object(Client, "request", return_value={}),
        mock.patch.object(Client, "get", side_effect=fake_get),
        pytest.raises(WaitTimeout),
    ):
        c.delete(Deadline(), REF, wait=0.05)
    assert time.monotonic() - start < 0.5
    assert seen
    assert all(rem is not None and rem <= 0.05 for rem in seen)


@pytest.mark.parametrize(
    ("call", "body"),
    [
        (lambda c: c.get(Deadline(), REF), b""),  # the old code returned None: "not there"
        (lambda c: c.list(Deadline(), ListOptions("v1", "Pod")), b""),
        (lambda c: c.list(Deadline(), ListOptions("v1", "Pod")), b"{}"),  # the old code returned []
        (lambda c: c.list(Deadline(), ListOptions("v1", "Pod")), b'{"items": "x"}'),
        (lambda c: c.server_version(Deadline()), b"{}"),  # the old code returned ""
        (lambda c: c.server_version(Deadline()), b'{"gitVersion": 5}'),
        (lambda c: c.server_version(Deadline()), b""),
        (lambda c: c.node_proxy(Deadline(), "w1", "proxy/configz"), b""),
    ],
)
def test_an_answer_of_a_wrong_form_is_json_error(call: Any, body: bytes) -> None:
    c = client()
    with (
        mock.patch.object(Client, "_mapping", return_value=PODS),
        mock.patch.object(Client, "request_bytes", return_value=body),
        pytest.raises(JSONError),
    ):
        call(c)


@pytest.mark.parametrize("body", [b'{"items": []}', b'{"items": null}'])
def test_an_empty_list_is_an_answer(body: bytes) -> None:
    c = client()
    with (
        mock.patch.object(Client, "_mapping", return_value=PODS),
        mock.patch.object(Client, "request_bytes", return_value=body),
    ):
        found = c.list(Deadline(), ListOptions("v1", "Pod"))
        assert isinstance(found, Items)
        assert not found
