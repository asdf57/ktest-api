"""node.systemd.restart(): the exact command under sudo, NotFound for a missing unit, and the limits."""

from typing import Any, override

from _fake import SDKTestCase, fake_platform

from ktest_api import CommandFailed, InvalidValue, Limits, NotFound, Refused, Result
from ktest_api._inventory import Node as SiteNode

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]


def answer(rc: int, stderr: str = "") -> Any:
    return lambda **_: Result(rc, "", stderr, 0.0)


class RestartTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def sent(self) -> list[tuple[Any, bool]]:
        return [(c["cmd"], c["sudo"]) for m, c in self.calls if m == "exec"]

    def test_the_exact_command_under_sudo(self) -> None:
        self.assertIsNone(self.node_named("w1").systemd.restart("kubelet"))
        self.assertEqual(self.sent(), [(["systemctl", "restart", "--", "kubelet"], True)])

    def test_a_missing_unit_raises_not_found(self) -> None:
        self.answer("exec", answer(5, "Failed to restart nosuch.service: Unit nosuch.service not found.\n"))
        with self.assertRaisesRegex(NotFound, "w1: no systemd unit nosuch"):
            self.node_named("w1").systemd.restart("nosuch")

    def test_a_failed_start_raises_command_failed(self) -> None:
        self.answer("exec", answer(1, "Job for kubelet.service failed because the control process exited.\n"))
        with self.assertRaisesRegex(CommandFailed, "Job for kubelet.service failed"):
            self.node_named("w1").systemd.restart("kubelet")

    def test_a_missing_systemctl_is_not_not_found(self) -> None:
        self.answer("exec", answer(127, "sh: systemctl: not found\n"))
        with self.assertRaises(CommandFailed):
            self.node_named("w1").systemd.restart("kubelet")

    def test_a_glob_or_a_bad_name_runs_nothing(self) -> None:
        for name in ("kube*", "a b", "-x", ""):
            with self.subTest(name=name), self.assertRaises(InvalidValue):
                self.node_named("w1").systemd.restart(name)
        with self.assertRaises(TypeError):
            self.node_named("w1").systemd.restart(1)  # ty: ignore[invalid-argument-type]
        self.assertEqual(self.sent(), [])

    def test_read_only_refuses_it_first(self) -> None:
        node = fake_platform(self.fake, Limits(read_only=True)).node("w1")
        assert node is not None
        with self.assertRaisesRegex(Refused, r"w1: systemd.restart\(\): the limits refuse it \(read_only\)"):
            node.systemd.restart("kube*")
        self.assertEqual(self.sent(), [])
