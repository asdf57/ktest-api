"""Waits on the cluster: nodes Ready, pods settled, new boots, and any condition."""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, TypeVar, overload

from . import _values
from ._kube import count_states, format_counts, pod_states
from ._proc import Deadline
from ._util import PROGRESS_EVERY, Duration, name_of, node_selector, progress_line, seconds
from .errors import JSONError, KubeError, Unreachable, WaitTimeout
from .kubernetes import K8sNode, Pod
from .result import WaitResult

if TYPE_CHECKING:
    from .kubernetes import Kubernetes
    from .node import Node

log = logging.getLogger("ktest_api")
T = TypeVar("T")

# The failures of an API call that do not stop a wait: the API can be down while a node reboots.
API_DOWN = (KubeError, Unreachable, WaitTimeout, JSONError)


class Wait:
    """Waits on a cluster, and waits on a condition (until). Each long wait writes a "still waiting"
    line to the log each minute."""

    def __init__(self, kubernetes: Kubernetes) -> None:
        """Keep the Kubernetes client of the waits. Sends no request.

        Raises:
            Nothing."""
        self._k8s = kubernetes

    @staticmethod
    def _finish(what: str, result: WaitResult, check: bool) -> WaitResult:
        """Returns the result. Raises WaitTimeout if the result is not ok and check is true."""
        if not result.ok and check:
            raise WaitTimeout(what, result)
        return result

    def node_ready(
        self,
        node: "Node | str",
        boot_id: str | None = None,
        timeout: Duration = "10m",
        interval: Duration = "2s",
        check: bool = True,
        stopping: threading.Event | None = None,
    ) -> WaitResult:
        """Wait until the node is Ready in the API. If boot_id is given, wait also until the API reports
        this boot ID. The wait asks each `interval` (default 2 s). An API error (KubeError, JSONError,
        Unreachable, WaitTimeout) does not stop the wait: it goes into the state. A node that is not in the
        API is not Ready: the wait continues. With `stopping`, the wait writes no "still waiting" lines and
        returns a false WaitResult without raising if `stopping` is set first.

        Returns:
            A true WaitResult when the node is Ready; its state has ready, boot_id and unschedulable. With
            check=False (or if `stopping` is set first), a false WaitResult; its state is the last state,
            the last API error, or "stopped".

        Raises:
            WaitTimeout: the time runs out (check=True).
            InvalidValue: `timeout` or `interval` is not a duration, the node name is not a DNS subdomain,
                or boot_id is "".
            TypeError: the node is not a Node or a str, boot_id is not a str or None, `timeout` or
                `interval` is not a str or a number, check is not a bool, or `stopping` is not a
                threading.Event or None.
            Refused: Limits.kinds does not have the kind Node. The wait stops at once."""
        name, limit, step = _values.node_name(name_of(node)), seconds(timeout), seconds(interval)
        _values.optional_filter(boot_id, "boot_id")
        _values.boolean(check, "check")
        if stopping is not None:
            _values.instance(stopping, threading.Event, "stopping")
        start = reported = time.monotonic()
        deadline = Deadline(limit)
        stop = stopping or threading.Event()
        last: Any = ""
        seen = False
        while not stop.is_set():
            status = "the API does not answer"
            req = deadline.capped(60) if limit > 0 else Deadline()
            try:
                st = self._k8s._node(name, deadline=req) or K8sNode.from_raw(  # noqa: SLF001  # one unit with Kubernetes
                    {"metadata": {"name": name}}
                )  # no node: empty fields
            except API_DOWN as e:
                if not (deadline.expired() and seen):
                    last = str(e)
                    seen = True
            else:
                last = st.to_json()
                seen = True
                if st.ready and (not boot_id or st.boot_id == boot_id):
                    return WaitResult(True, time.monotonic() - start, last)
                status = "Ready, old boot" if st.ready else "not Ready"
            if stopping is None and time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                log.info(progress_line(f"{name} Ready", reported - start, limit, status))
            if not stop.is_set() and deadline.expired():
                return self._finish(f"{name} Ready", WaitResult(False, time.monotonic() - start, last), check)
            rem = deadline.remaining()
            stop.wait(step if rem is None else min(step, rem))
            if not stop.is_set() and deadline.expired():
                return self._finish(f"{name} Ready", WaitResult(False, time.monotonic() - start, last), check)
        return WaitResult(False, time.monotonic() - start, last if seen else "stopped")

    def pods_settled(
        self,
        node: "Node | str",
        namespace: str | None = None,
        timeout: Duration = "10m",
        interval: Duration = "5s",
        check: bool = True,
        stopping: threading.Event | None = None,
    ) -> WaitResult:
        """Wait until each pod on the node is Running and Ready, or finished, and no pod is Terminating. An API
        error (KubeError, JSONError, Unreachable, WaitTimeout) does not stop the wait: it goes into the
        state. A node with no pods is settled. With `stopping`, the wait writes no "still waiting" lines and
        returns a false WaitResult without raising if `stopping` is set first.

        Returns:
            A true WaitResult when the pods are settled. Its state has counts, summary, unsettled (at most
            20) and pods (the count of pods). With check=False (or if `stopping` is set first), a false
            WaitResult; its state is the last state, {"error": ...} with the last API error, or
            {"stopped": True}.

        Raises:
            WaitTimeout: the time runs out (check=True).
            InvalidValue: `timeout` or `interval` is not a duration, the namespace has a wrong form, or the node
                name is not a DNS subdomain.
            TypeError: the node is not a Node or a str, the namespace is not a str, `timeout` or `interval`
                is not a str or a number, check is not a bool, or `stopping` is not a threading.Event or None.
            Refused: Limits.kinds does not have the kind Pod. The wait stops at once."""
        name, fields = name_of(node), node_selector(node)
        limit, step = seconds(timeout), seconds(interval)
        _values.boolean(check, "check")
        if namespace is not None:
            _values.namespace(namespace)
        if stopping is not None:
            _values.instance(stopping, threading.Event, "stopping")
        start = reported = time.monotonic()
        deadline = Deadline(limit)
        stop = stopping or threading.Event()
        last: dict[str, Any] = {}
        while not stop.is_set():
            state: dict[str, Any] = {}
            req = deadline.capped(60) if limit > 0 else Deadline()
            try:
                states = pod_states(
                    self._k8s._list(  # noqa: SLF001  # one unit with Kubernetes
                        "v1",
                        "Pod",
                        namespace=namespace,
                        all_namespaces=namespace is None,
                        field_selector=fields,
                        deadline=req,
                    )
                )
            except API_DOWN as e:
                state = dict(last) if (deadline.expired() and last) else {"error": str(e)}
            else:
                unsettled = [p for p in states if not p.settled]
                counts = count_states(states)
                state.update(
                    counts=counts,
                    summary=format_counts(counts),
                    unsettled=[p.to_json() for p in unsettled[:20]],
                    pods=len(states),
                )
                if not unsettled:
                    return WaitResult(True, time.monotonic() - start, state)
            last = state
            if stopping is None and time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                status = state.get("summary") or state.get("error")
                log.info(progress_line(f"pods settled on {name}", reported - start, limit, status))
            if not stop.is_set() and deadline.expired():
                return self._finish(
                    f"pods settled on {name}", WaitResult(False, time.monotonic() - start, state), check
                )
            rem = deadline.remaining()
            stop.wait(step if rem is None else min(step, rem))
            if not stop.is_set() and deadline.expired():
                return self._finish(
                    f"pods settled on {name}", WaitResult(False, time.monotonic() - start, state), check
                )
        return WaitResult(False, time.monotonic() - start, last or {"stopped": True})

    def pods_ready(
        self,
        namespace: str | None = None,
        label_selector: str | None = None,
        node: "Node | str | None" = None,
        name: str | None = None,
        min_count: int = 0,
        timeout: Duration = "10m",
        interval: Duration = "5s",
        check: bool = True,
        stopping: threading.Event | None = None,
    ) -> WaitResult:
        """Wait until at least min_count pods match and each pod that matches is ready (Pod.ready: each
        container is ready). The filters are those of k8s.pods(). Each `interval`, the wait reads a new list
        of the pods. An API error (KubeError, JSONError, Unreachable, WaitTimeout) does not stop the wait: it
        goes into the state. With min_count 0, no match is a success. With `stopping`, the wait writes no
        "still waiting" lines and returns a false WaitResult without raising if `stopping` is set first.

        Returns:
            A true WaitResult when the pods are ready. Its state has counts, summary, ready, not_ready (at
            most 20) and pods (the count of pods). With check=False (or if `stopping` is set first), a false
            WaitResult; its state is the last state, {"error": ...} with the last API error, or
            {"stopped": True}.

        Raises:
            WaitTimeout: the time runs out (check=True).
            InvalidValue: min_count is less than 0, `timeout` or `interval` is not a duration, the namespace
                or the node name has a wrong form, the label selector has a lone surrogate, `name` is not
                a valid regexp, or the node, the label selector or `name` is "".
            TypeError: the node is not a Node or a str, the namespace, the label selector or `name` is not
                a str, min_count is not an int, `timeout` or `interval` is not a str or a number, check is
                not a bool, or `stopping` is not a threading.Event or None.
            Refused: Limits.kinds does not have the kind Pod. The wait stops at once."""
        _values.count(min_count, "min_count", minimum=0)
        limit, step = seconds(timeout), seconds(interval)
        _values.boolean(check, "check")
        if stopping is not None:
            _values.instance(stopping, threading.Event, "stopping")
        what = _pods_ready_what(namespace, label_selector, node, name)
        start = reported = time.monotonic()
        deadline = Deadline(limit)
        stop = stopping or threading.Event()
        last: dict[str, Any] = {}
        while not stop.is_set():
            state: dict[str, Any] = {}
            req = deadline.capped(60) if limit > 0 else Deadline()
            try:
                pods = self._k8s._pods(  # noqa: SLF001  # one unit with Kubernetes
                    namespace, label_selector, node, name, deadline=req
                )
            except API_DOWN as e:
                state = dict(last) if (deadline.expired() and last) else {"error": str(e)}
            else:
                not_ready = [p for p in pods if not p.ready]
                counts = dict(Counter(p.state for p in pods))
                ready = len(pods) - len(not_ready)
                state.update(
                    counts=counts,
                    summary=f"{ready} of {len(pods)} ready (min_count {min_count}) {format_counts(counts)}".strip(),
                    ready=ready,
                    not_ready=[_not_ready_row(p) for p in not_ready[:20]],
                    pods=len(pods),
                )
                if len(pods) >= min_count and not not_ready:
                    return WaitResult(True, time.monotonic() - start, state)
            last = state
            if stopping is None and time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                status = state.get("summary") or state.get("error")
                log.info(progress_line(what, reported - start, limit, status))
            if not stop.is_set() and deadline.expired():
                return self._finish(what, WaitResult(False, time.monotonic() - start, state), check)
            rem = deadline.remaining()
            stop.wait(step if rem is None else min(step, rem))
            if not stop.is_set() and deadline.expired():
                return self._finish(what, WaitResult(False, time.monotonic() - start, state), check)
        return WaitResult(False, time.monotonic() - start, last or {"stopped": True})

    def new_boot(
        self,
        node: "Node | str",
        old_boot_id: str,
        timeout: Duration = "30m",
        interval: Duration = "1s",
        check: bool = True,
        stopping: threading.Event | None = None,
    ) -> bool:
        """Wait until the API reports a boot ID other than old_boot_id for the node. An API error (KubeError,
        JSONError, Unreachable, WaitTimeout), a node that is not in the API, or an empty boot ID does not
        stop the wait.

        Returns:
            True when the boot ID changes. False if `stopping` is set first, or if the time runs out with
            check=False.

        Raises:
            WaitTimeout: the time runs out (check=True). Its state is the last state, as in node_ready():
                ready, boot_id and unschedulable of the node, or the text of the last API error.
            InvalidValue: `timeout` or `interval` is not a duration, or the node name is not a DNS subdomain.
            TypeError: the node is not a Node or a str, old_boot_id is not a str, `timeout` or `interval` is
                not a str or a number, check is not a bool, or `stopping` is not a threading.Event or None.
            Refused: Limits.kinds does not have the kind Node. The wait stops at once."""
        name = _values.node_name(name_of(node))
        _values.text(old_boot_id, "old_boot_id")
        limit = seconds(timeout)
        deadline = Deadline(limit)
        seen: dict[str, Any] = {"state": None}
        return (
            self.until(
                lambda: self._boot_changed(name, old_boot_id, seen, deadline, limit),
                timeout=limit,
                interval=interval,
                what=f"{name} new boot in the API",
                check=check,
                stopping=stopping,
                status=lambda: seen["state"],
            )
            is not None
        )

    def _boot_changed(
        self, name: str, old_boot_id: str, seen: dict[str, Any], deadline: Deadline, limit: float
    ) -> bool:
        """Returns True if the API reports a boot ID that is not empty and not old_boot_id. An API error
        (KubeError, JSONError, Unreachable, WaitTimeout) or no node in the API returns False. It puts the state
        that it saw in seen["state"]: the fields of K8sNode.to_json(), or the text of the API error. Raises
        Refused if Limits.kinds does not have the kind Node."""
        req = deadline.capped(60) if limit > 0 else Deadline()
        try:
            st = self._k8s._node(name, deadline=req) or K8sNode.from_raw(  # noqa: SLF001  # one unit with Kubernetes
                {"metadata": {"name": name}}
            )  # no node: empty fields
        except API_DOWN as e:
            if not (deadline.expired() and seen["state"] is not None):
                seen["state"] = str(e)
            return False  # the API can be unreachable while the node reboots
        seen["state"] = st.to_json()
        return bool(st.boot_id) and st.boot_id != old_boot_id

    @overload
    def until(
        self,
        fn: Callable[[], T | None | Literal[False]],
        timeout: Duration = "10m",
        interval: Duration = "5s",
        what: str = "condition",
        check: Literal[True] = True,
        stopping: None = None,
        status: Callable[[], object] | None = None,
        report_every: Duration = PROGRESS_EVERY,
    ) -> T: ...

    @overload
    def until(
        self,
        fn: Callable[[], T | None | Literal[False]],
        timeout: Duration = "10m",
        interval: Duration = "5s",
        what: str = "condition",
        check: bool = True,
        stopping: threading.Event | None = None,
        status: Callable[[], object] | None = None,
        report_every: Duration = PROGRESS_EVERY,
    ) -> T | None: ...

    def until(
        self,
        fn: Callable[[], T | None | Literal[False]],
        timeout: Duration = "10m",
        interval: Duration = "5s",
        what: str = "condition",
        check: bool = True,
        stopping: threading.Event | None = None,
        status: Callable[[], object] | None = None,
        report_every: Duration = PROGRESS_EVERY,
    ) -> T | None:
        """Call fn() each `interval` until it returns a true value. Each `report_every` seconds (default 60),
        the log shows that the wait continues, with status() if it is given (for example "40 of 99 pods
        run"). The wait checks this after each call of fn(), so the lines come at most once in each
        `interval`. With `stopping`, the wait writes no such lines: the caller runs such a wait in a
        background task.
        An exception of fn() or status() stops the wait and goes to the caller as it is.

        Returns:
            The first true value of fn(). None if `stopping` is set first, or if the time runs out with
            check=False.

        Raises:
            WaitTimeout: the time runs out (check=True). Its result has ok False, the elapsed seconds and
                the last state: the value of status() if status is given, else the last value of fn() (a
                false value, for example None).
            InvalidValue: `timeout`, `interval` or `report_every` is not a duration, or it is negative.
            TypeError: `timeout`, `interval` or `report_every` is not a str, an int or a float, fn is not a
                function, status is not a function or None, `what` is not a str, check is not a bool, or
                `stopping` is not a threading.Event or None. The wait calls nothing."""
        limit, step, every = seconds(timeout), seconds(interval), seconds(report_every)
        _values.function(fn, "fn")
        _values.text(what, "what")
        _values.boolean(check, "check")
        if status is not None:
            _values.function(status, "status")
        if stopping is not None:
            _values.instance(stopping, threading.Event, "stopping")
        started = time.monotonic()
        reported = started
        deadline = Deadline(limit)
        stop = stopping or threading.Event()
        while not stop.is_set():
            value = fn()
            if value:
                return value
            elapsed = time.monotonic() - started
            if stopping is None and time.monotonic() - reported >= every:
                reported = time.monotonic()
                log.info(progress_line(what, elapsed, limit, status() if status else None))
            if not stop.is_set() and deadline.expired():
                if check:
                    state = status() if status else value
                    raise WaitTimeout(what, WaitResult(ok=False, elapsed=elapsed, state=state))
                return None
            rem = deadline.remaining()
            stop.wait(step if rem is None else min(step, rem))
            if not stop.is_set() and deadline.expired():
                if check:
                    state = status() if status else value
                    raise WaitTimeout(what, WaitResult(ok=False, elapsed=time.monotonic() - started, state=state))
                return None
        return None


def _pods_ready_what(
    namespace: str | None, label_selector: str | None, node: "Node | str | None", name: str | None
) -> str:
    """Returns the name of a pods_ready() wait for the log and for WaitTimeout, with the filters that the
    caller gives, for example "pods ready (namespace=web, label_selector=app=web)". Raises TypeError if the
    node is not a Node or a str."""
    filters = {"namespace": namespace, "label_selector": label_selector, "node": node, "name": name}
    given = [f"{k}={name_of(v) if k == 'node' else v}" for k, v in filters.items() if v]
    return f"pods ready ({', '.join(given)})" if given else "pods ready"


def _not_ready_row(pod: Pod) -> dict[str, Any]:
    """Returns a pod that is not ready, for the state of a wait: its namespace, its name, its state and the
    names of its containers that are not ready. Raises nothing."""
    containers = [c.name for c in pod.containers if not c.init and not c.ready]
    return {"namespace": pod.namespace, "name": pod.name, "state": pod.state, "not_ready": containers}
