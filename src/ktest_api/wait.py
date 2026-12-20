"""Waits on the cluster: nodes Ready, pods settled, new boots, and any condition."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any, Literal, TYPE_CHECKING, TypeAlias, overload, TypeVar

from ._kube import count_states, format_counts, pod_states
from .errors import KubeError
from .errors import JSONError
from ._util import PROGRESS_EVERY, progress_line
from .result import WaitResult
from .errors import WaitTimeout
from ._util import Duration, name_of, seconds

from .kubernetes import NodeStatus

if TYPE_CHECKING:
    from .kubernetes import Kubernetes
    from .node import Node

log = logging.getLogger("ktest_api")
T = TypeVar("T")


OnTimeout: TypeAlias = Literal["raise", "return"]


class Wait:
    """Waits on a cluster, and waits on a condition (until). Each long wait writes a "still waiting"
    line to the log each minute."""

    def __init__(self, kubernetes: Kubernetes) -> None:
        self._k8s = kubernetes

    @staticmethod
    def _finish(what: str, result: WaitResult, on_timeout: OnTimeout) -> WaitResult:
        if not result.ok and on_timeout == "raise":
            raise WaitTimeout(what, result)
        return result

    def node_ready(
        self, node: "Node | str", boot_id: str | None = None, timeout: Duration = "10m", on_timeout: OnTimeout = "raise"
    ) -> WaitResult:
        """Wait until the node is Ready in the API, and reports boot_id if it is given. An API error does not
        stop the wait: it goes into the state.

        Returns:
            The WaitResult. With on_timeout="return", a false WaitResult if the time runs out.

        Raises:
            WaitTimeout: the time runs out (on_timeout="raise").
            InvalidValue: `timeout` is not a duration."""
        name, limit = name_of(node), seconds(timeout)
        start = reported = time.monotonic()
        while True:
            status = "the API does not answer"
            try:
                st = self._k8s.node_status(name) or NodeStatus.from_raw({})
            except KubeError as e:
                last: Any = str(e)
            else:
                last = st.to_json()
                if st.ready and (not boot_id or st.boot_id == boot_id):
                    result = WaitResult(True, time.monotonic() - start, last)
                    break
                status = "Ready, old boot" if st.ready else "not Ready"
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                log.info(progress_line(f"{name} Ready", reported - start, limit, status))
            if time.monotonic() - start > limit:
                result = WaitResult(False, time.monotonic() - start, last)
                break
            time.sleep(2)
        return self._finish(f"{name_of(node)} Ready", result, on_timeout)

    def pods_settled(
        self,
        node: "Node | str",
        namespace: str | None = None,
        timeout: Duration = "10m",
        interval: Duration = "5s",
        on_timeout: OnTimeout = "raise",
    ) -> WaitResult:
        """Wait until each pod on the node is Running and Ready, or finished, and no pod is Terminating. An API
        error does not stop the wait: it goes into the state.

        Returns:
            The WaitResult. With on_timeout="return", a false WaitResult if the time runs out.

        Raises:
            WaitTimeout: the time runs out (on_timeout="raise").
            InvalidValue: `timeout` or `interval` is not a duration."""
        name, limit = name_of(node), seconds(timeout)
        start = reported = time.monotonic()
        while True:
            state: dict[str, Any] = {}
            try:
                states = pod_states(
                    self._k8s.list(
                        "v1",
                        "Pod",
                        namespace=namespace,
                        all_namespaces=namespace is None,
                        field_selector=f"spec.nodeName={name}",
                    )
                )
            except KubeError as e:
                state["error"] = str(e)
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
                    result = WaitResult(True, time.monotonic() - start, state)
                    break
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                status = state.get("summary") or state.get("error")
                log.info(progress_line(f"pods settled on {name}", reported - start, limit, status))
            if time.monotonic() - start > limit:
                result = WaitResult(False, time.monotonic() - start, state)
                break
            time.sleep(seconds(interval))
        return self._finish(f"pods settled on {name_of(node)}", result, on_timeout)

    def new_boot(
        self,
        node: "Node | str",
        old_boot_id: str,
        timeout: Duration = "30m",
        interval: Duration = 1,
        stopping: threading.Event | None = None,
    ) -> bool:
        """Wait until the API reports a boot ID other than old_boot_id for the node. An API error does not stop
        the wait.

        Returns:
            True when the boot ID changes. False if `stopping` is set first.

        Raises:
            WaitTimeout: the time runs out.
            InvalidValue: `timeout` or `interval` is not a duration."""
        return (
            self.until(
                lambda: self._boot_changed(node, old_boot_id),
                timeout=timeout,
                interval=interval,
                what=f"{name_of(node)} new boot in the API",
                stopping=stopping,
                on_timeout="raise",
            )
            is not None
        )

    def _boot_changed(self, node: "Node | str", old_boot_id: str) -> bool:
        """True if the API reports a boot ID other than old_boot_id."""
        try:
            status = self._k8s.node_status(node)
            current = status.boot_id if status is not None else ""
        except (KubeError, JSONError):
            return False  # the API can be unreachable while the node reboots
        return bool(current) and current != old_boot_id

    @overload
    def until(
        self,
        fn: Callable[[], T | None | Literal[False]],
        timeout: Duration = 600,
        interval: Duration = 5,
        what: str = "condition",
        on_timeout: Literal["raise"] = "raise",
        stopping: None = None,
        status: Callable[[], object] | None = None,
        report_every: Duration = PROGRESS_EVERY,
    ) -> T: ...

    @overload
    def until(
        self,
        fn: Callable[[], T | None | Literal[False]],
        timeout: Duration = 600,
        interval: Duration = 5,
        what: str = "condition",
        on_timeout: OnTimeout = "raise",
        stopping: threading.Event | None = None,
        status: Callable[[], object] | None = None,
        report_every: Duration = PROGRESS_EVERY,
    ) -> T | None: ...

    def until(
        self,
        fn: Callable[[], T | None | Literal[False]],
        timeout: Duration = 600,
        interval: Duration = 5,
        what: str = "condition",
        on_timeout: OnTimeout = "raise",
        stopping: threading.Event | None = None,
        status: Callable[[], object] | None = None,
        report_every: Duration = PROGRESS_EVERY,
    ) -> T | None:
        """Call fn() each `interval` until it returns a true value. Each `report_every` seconds (default 60),
        the log shows that the wait continues, with status() if it is given (for example "40 of 99 pods
        run"). The wait checks this after each call of fn(), so the lines come at most once in each
        `interval`. A wait with `stopping` runs in a background task and does not write these lines.

        Returns:
            The first true value of fn(). None if `stopping` is set first, or if the time runs out with
            on_timeout="return".

        Raises:
            WaitTimeout: the time runs out (on_timeout="raise").
            InvalidValue: a duration param is not a duration.
            An exception of fn() or status() goes to the caller as it is."""
        started = time.monotonic()
        reported = started
        stop = stopping or threading.Event()
        while not stop.is_set():
            value = fn()
            if value:
                return value
            elapsed = time.monotonic() - started
            if stopping is None and time.monotonic() - reported >= seconds(report_every):
                reported = time.monotonic()
                log.info(progress_line(what, elapsed, seconds(timeout), status() if status else None))
            if elapsed > seconds(timeout):
                if on_timeout == "raise":
                    raise WaitTimeout(what, WaitResult(ok=False, elapsed=elapsed, state=None))
                return None
            stop.wait(seconds(interval))
        return None
