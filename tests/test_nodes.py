import os
import pathlib
import subprocess
import tempfile
import threading
import unittest
from typing import Any, override
from unittest import mock

from _fake import SDKTestCase, fake_platform

from ktest_api import (
    CommandFailed,
    Error,
    FileContent,
    InvalidValue,
    Limits,
    Node,
    NotFound,
    Result,
    Unreachable,
    WaitTimeout,
)
from ktest_api._inventory import Node as SiteNode
from ktest_api._proc import Deadline
from ktest_api._ssh import Client as SSHClient
from ktest_api.ansible import InventoryEntry

NODES = [
    SiteNode("cp1", "10.0.0.1", in_cluster=True),
    SiteNode("w1", "10.0.0.3", in_cluster=True),
    SiteNode("cp2", "10.0.0.2", in_cluster=True),
    SiteNode("extra", "10.0.0.9", in_cluster=False),  # not in the inventory
    SiteNode("pat-i01", "10.1.1.123", in_cluster=True, inventory_name="10.1.1.123"),  # listed by IP
    SiteNode("pat-i02", "10.1.1.124", in_cluster=True),  # listed by IP, found through ansible_host
]
INVENTORY = {
    h.name: h
    for h in [
        InventoryEntry("cp1", ["k8s", "k8s_coordinators"], {"api_port": 6443}),
        InventoryEntry("cp2", ["k8s", "k8s_coordinators"], {"api_port": 6443, "etcd_member": True}),
        InventoryEntry("w1", ["k8s", "k8s_workers"], {}),
        InventoryEntry("10.1.1.123", ["infra"], {"kube_host_name": "pat-i01"}),
        InventoryEntry("pat-2", ["infra"], {"ansible_host": "10.1.1.124"}),
    ]
}
GROUP_VARS = {
    "all": {"site_name": "lab"},
    "k8s": {"k8s_version": "1.31"},
    "k8s_coordinators": {"api_port": 6443},
    "infra": {},
    "spare": {},  # a group with no node of the site
}


class NodesTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        self.answer("inventory", INVENTORY)
        self.answer("group_vars", GROUP_VARS)

    def test_nodes_in_site_order(self) -> None:
        self.assertEqual([n.name for n in self.t.nodes], ["cp1", "w1", "cp2", "extra", "pat-i01", "pat-i02"])
        self.assertEqual(self.node_named("w1").address, "10.0.0.3")
        self.assertEqual(
            [n.name for n in self.t.nodes.others("w1") or []], ["cp1", "cp2", "extra", "pat-i01", "pat-i02"]
        )

    def test_an_unknown_node_is_none(self) -> None:
        self.assertIsNone(self.t.node("w2"))
        self.assertIsNone(self.t.nodes.get("w2"))

    def test_others_of_an_unknown_node_is_none(self) -> None:
        # R1: a node that is not there is None, as get().
        self.assertIsNone(self.t.nodes.others("w2"))

    def test_groups_and_vars_from_the_inventory(self) -> None:
        cp2 = self.node_named("cp2")
        self.assertEqual(cp2.inventory.groups, ["k8s", "k8s_coordinators"])
        self.assertTrue(cp2.inventory.hostvars["etcd_member"])

    def test_inventory_is_read_once_and_vars_are_copies(self) -> None:
        cp2 = self.node_named("cp2")
        cp2.inventory.hostvars["etcd_member"] = False
        self.assertTrue(cp2.inventory.hostvars["etcd_member"])
        self.assertEqual(self.methods().count("inventory"), 1)

    def test_group_vars(self) -> None:
        self.assertEqual(self.t.nodes.group_vars("k8s"), {"k8s_version": "1.31"})
        self.assertEqual(self.t.nodes.group_vars("all"), {"site_name": "lab"})
        self.assertIsNone(self.t.nodes.group_vars("no_such_group"))

    def test_a_name_and_an_ip_address_give_the_same_node(self) -> None:
        node = self.node_named("pat-i01")
        self.assertIs(self.node_named("10.1.1.123"), node)
        self.assertEqual((node.name, node.address, node.inventory_name), ("pat-i01", "10.1.1.123", "10.1.1.123"))

    def test_an_inventory_by_ip_address_gives_the_groups_and_the_vars(self) -> None:
        self.assertEqual(self.node_named("pat-i01").inventory.groups, ["infra"])
        self.assertEqual(self.node_named("pat-i01").inventory.hostvars["kube_host_name"], "pat-i01")
        self.assertEqual(self.node_named("pat-i02").inventory.host, "pat-2")  # through ansible_host
        self.assertEqual([n.name for n in self.t.nodes.group("infra") or []], ["pat-i01", "pat-i02"])

    def test_the_group_all_has_each_node(self) -> None:
        # As in Ansible, each host is in "all". The groups of a node leave out "all", as group_names.
        self.assertEqual([n.name for n in self.t.nodes.group("all") or []], sorted(n.name for n in self.t.nodes))
        self.assertNotIn("all", self.node_named("cp2").inventory.groups)

    def test_a_group_that_is_not_there_is_none(self) -> None:
        # R1: the group does not exist: None, as group_vars(). A group with no node of the site is empty.
        self.assertIsNone(self.t.nodes.group("no_such_group"))
        spare = self.t.nodes.group("spare")
        assert spare is not None
        self.assertEqual(list(spare), [])

    def test_an_exact_command_with_cwd_is_an_invalid_value(self) -> None:
        with self.assertRaises(InvalidValue):
            self.node_named("w1").run(["ls"], cwd="/tmp")

    def test_node_missing_from_the_inventory(self) -> None:
        extra = self.node_named("extra")
        self.assertEqual(extra.inventory.groups, [])
        self.assertEqual(extra.inventory.hostvars, {})

    def test_run_is_concurrent_and_keeps_node_order(self) -> None:
        all_started = threading.Barrier(len(NODES), timeout=5)  # passes only if all nodes run at the same time
        self.assertEqual(
            self.t.nodes.run(lambda node: _name_after(all_started, node)),
            ["cp1", "w1", "cp2", "extra", "pat-i01", "pat-i02"],
        )

    def test_run_finishes_every_node_then_raises_the_first_failure(self) -> None:
        finished: list[str] = []
        with self.assertRaises(RuntimeError) as raised:
            self.t.nodes.run(lambda node: _fail_on_w1_and_extra(node, finished))
        self.assertEqual(str(raised.exception), "w1")
        self.assertIn("failed on 2 of 6 nodes: w1, extra", raised.exception.__notes__[0])
        self.assertEqual(sorted(finished), ["cp1", "cp2", "pat-i01", "pat-i02"])


class NodeCommandTest(SDKTestCase):
    """The node is this machine. Its commands run here with sh, on files in a temporary directory."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        self.answer("exec", _run_here)
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        pathlib.Path(self.dir, "hostname").write_text("w1\n", encoding="utf-8")
        pathlib.Path(self.dir, "empty").touch()
        self.node = self.node_named("w1")

    def test_file_content_or_none(self) -> None:
        self.assertEqual(self.node.file(f"{self.dir}/hostname"), FileContent(f"{self.dir}/hostname", "w1\n", False))
        self.assertEqual(self.node.file(f"{self.dir}/empty"), FileContent(f"{self.dir}/empty", "", False))
        self.assertIsNone(self.node.file(f"{self.dir}/nope"))

    def test_has_file(self) -> None:
        self.assertTrue(self.node.has_file(f"{self.dir}/empty"))
        self.assertTrue(self.node.has_file(self.dir))
        self.assertFalse(self.node.has_file(f"{self.dir}/nope"))

    def test_a_path_under_a_regular_file_is_not_there(self) -> None:
        under = f"{self.dir}/hostname/x"  # "Not a directory" (ENOTDIR)
        self.assertFalse(self.node.has_file(under))
        self.assertIsNone(self.node.file(under))
        self.assertIsNone(self.node.real_path(under))
        self.assertEqual(self.node.sysctl(["net.ipv4.ip_forward.x"]), {"net.ipv4.ip_forward.x": None})

    def test_a_missing_program_is_a_failure_not_a_missing_file(self) -> None:
        env = Result(127, "", "env: 'openssl': No such file or directory\n", 0.0)
        self.answer("exec", lambda **_: env)
        with self.assertRaisesRegex(CommandFailed, "exited 127"):
            self.node.certificate(f"{self.dir}/cert.pem", sudo=False)
        broken = Result(1, "", "ofed_info: /usr/share/ofed: not found\n", 0.0)  # installed, but it fails
        self.answer("exec", lambda **_: broken)
        with self.assertRaises(CommandFailed):
            self.node.mlnx_ofed_version()

    def test_pull_of_a_directory_that_changes_while_tar_reads_is_a_failure(self) -> None:
        changed = Result(2, "", "tar: ./f: Cannot stat: No such file or directory\n", 0.0)
        self.answer("exec", lambda cmd, **_: changed if cmd[0] == "tar" else _run_here(cmd))
        with self.assertRaisesRegex(CommandFailed, "Cannot stat"):
            self.node.pull(self.dir, f"{self.dir}/out")
        with self.assertRaisesRegex(Error, "no directory"):
            self.node.pull(f"{self.dir}/nope", f"{self.dir}/out")

    def test_a_missing_cwd_with_another_stderr_line(self) -> None:
        marker = f"ktest-api: {self.dir}/nope is not a directory on w1"
        self.answer("exec", lambda **_: Result(1, "", f"sudo: unable to resolve host w1\n{marker}\n", 0.0))
        with self.assertRaisesRegex(NotFound, "nope is not a directory on w1"):
            self.node.run("true", cwd=f"{self.dir}/nope", sudo=True)

    def test_a_process_name_longer_than_the_kernel_comm_runs_nothing(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "at most 15 characters"):
            self.node.systemd.boot_timeline(processes=["kube-controller-manager"])
        self.assertNotIn("exec", self.methods())

    def test_the_comm_of_a_zombie(self) -> None:
        # ps cuts "<comm> <defunct>" to 15 characters; the args column has the full comm.
        ps = "  1777  3115 583240 Zs   git <defunct>   [git] <defunct>\n"
        ps += "  1561 1560       1 ZN   abcdefghijkl <d [abcdefghijkl] <defunct>\n"
        self.answer("exec", lambda **_: Result(0, ps, "", 0.0))
        self.assertEqual([p.comm for p in self.node.processes(r"^(git|abcdefghijkl)$")], ["git", "abcdefghijkl"])

    def test_run_has_no_sudo_unless_asked(self) -> None:
        self.node.run("true")
        self.assertFalse(self.calls[-1][1]["sudo"])
        self.node.run("true", sudo=True)
        self.assertTrue(self.calls[-1][1]["sudo"])

    def test_run_raises_when_the_command_fails_unless_check_is_off(self) -> None:
        self.assertEqual(self.node.run("exit 4", check=False).rc, 4)
        with self.assertRaises(CommandFailed):
            self.node.run("exit 4")

    def test_unit_timeline_orders_the_started_units_by_activation(self) -> None:
        show = "\n\n".join(
            [
                "Id=kubelet.service\nLoadState=loaded\nActiveState=active\nNRestarts=2\n"
                "InactiveExitTimestampMonotonic=30500000\nActiveEnterTimestampMonotonic=31000000",
                "Id=never.service\nLoadState=loaded\nActiveState=inactive\n"
                "InactiveExitTimestampMonotonic=0\nActiveEnterTimestampMonotonic=0",
                "Id=-.slice\nLoadState=loaded\nActiveState=active\nActiveEnterTimestampMonotonic=1000000",
                "Id=containerd.service\nLoadState=loaded\nActiveState=active\n"
                "InactiveExitTimestampMonotonic=20000000\nActiveEnterTimestampMonotonic=21500000",
            ]
        )
        listed = "kubelet.service loaded active running kubelet\n-.slice loaded active active Root Slice\n"
        self.answer("exec", lambda cmd, **_: Result(0, listed if cmd[1] == "list-units" else show, "", 0.0))
        units = self.node.systemd.unit_timeline()
        self.assertEqual([u.name for u in units], ["-.slice", "containerd.service", "kubelet.service"])
        self.assertEqual((units[2].activating, units[2].active, units[2].restarts), (30.5, 31.0, 2))
        cmd, sudo = self.calls[-1][1]["cmd"], self.calls[-1][1]["sudo"]
        self.assertEqual(
            (cmd[:2], cmd[-3:], sudo), (["systemctl", "show"], ["--", "kubelet.service", "-.slice"], False)
        )

    def test_run_in_a_directory(self) -> None:
        self.assertEqual(self.node.run("cat hostname", cwd=self.dir).stdout, "w1\n")
        self.assertEqual(self.node.run("pwd", cwd="/").stdout, "/\n")
        home = self.node.run("pwd").stdout
        self.assertEqual(self.node.run("pwd", cwd="~").stdout, home)
        with self.assertRaisesRegex(Error, "nope is not a directory on w1"):
            self.node.run("true", cwd=f"{self.dir}/nope")
        res = self.node.run("exit 1", cwd=self.dir, check=False)  # the exit code of the command itself
        self.assertEqual(res.rc, 1)
        with self.assertRaises(CommandFailed) as e:
            self.node.run("false", cwd=self.dir)
        self.assertIn("`false` exited 1", str(e.exception))  # the error shows the command of the caller

    def test_reachable_is_false_when_the_node_is_down(self) -> None:
        self.assertTrue(self.node.reachable())
        self.answer("exec", _down)
        self.assertFalse(self.node.reachable())


# A fake dpkg-query with the exit codes of the real one: 1 for "no match" and "not installed".
FAKE_DPKG = r"""#!/bin/sh
# Remove the "--" that ends the options. The pattern or the path can start with "-".
for a in "$@"; do shift; [ "$a" = "--" ] || set -- "$@" "$a"; done
case "$1 $2" in
  "-W -f") case "$4" in
      kube*) printf 'kubelet\t1.31.4-1.1\tamd64\thi \nkubernetes-cni\t1.5.1-1.1\tamd64\tii \n' ;;
      libc6|libc6:amd64) printf 'libc6\t2.41-12\tamd64\tii \n' ;;
      old-tool) printf 'old-tool\t0.1-1\tamd64\trc \n' ;;
      locked) echo "dpkg-query: error: the dpkg database is locked" >&2; exit 2 ;;
      *) echo "dpkg-query: no packages found matching $4" >&2; exit 1 ;;
    esac ;;
  "-S /opt/cni/bin/portmap") echo "kubernetes-cni: /opt/cni/bin/portmap" ;;
  "-S /usr/bin/x") printf 'diversion by y from: /usr/bin/x\nx-tools, x-extra: /usr/bin/x\n' ;;
  "-S "*) echo "dpkg-query: no path found matching pattern $2" >&2; exit 1 ;;
  "-L kubernetes-cni") printf '/.\n/opt\n/opt/cni/bin/portmap\n' ;;
  "-L "*) echo "Package '$2' is not installed." >&2; exit 1 ;;
  *) echo "dpkg-query: unknown option" >&2; exit 2 ;;
esac
"""


class PackagesTest(SDKTestCase):
    """The package questions of a node, against a fake dpkg-query on this machine."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        self.answer("exec", _run_here)
        bin_dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (bin_dir / "dpkg-query").write_text(FAKE_DPKG, encoding="utf-8")
        (bin_dir / "dpkg-query").chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}))
        self.node = self.node_named("w1")

    def test_packages_and_held(self) -> None:
        found = [(p.name, p.version, p.held) for p in self.node.dpkg.packages("kube*")]
        self.assertEqual(found, [("kubelet", "1.31.4-1.1", True), ("kubernetes-cni", "1.5.1-1.1", False)])
        self.assertEqual(self.node.dpkg.packages("nothing*"), [])
        self.assertFalse(self.calls[-1][1]["sudo"])  # dpkg-query needs no root

    def test_one_package_or_none(self) -> None:
        pkg = self.node.dpkg.package("libc6:amd64")
        self.assertEqual((pkg.name, pkg.version) if pkg else None, ("libc6", "2.41-12"))
        self.assertIsNone(self.node.dpkg.package("old-tool"))  # removed; only its config files are there
        self.assertIsNone(self.node.dpkg.package("nothing"))

    def test_the_package_of_a_file(self) -> None:
        self.assertEqual(self.node.dpkg.package_of("/opt/cni/bin/portmap"), "kubernetes-cni")
        self.assertEqual(self.node.dpkg.package_of("/usr/bin/x"), "x-tools")  # not the diversion
        self.assertIsNone(self.node.dpkg.package_of("/etc/nothing"))

    def test_the_files_of_a_package(self) -> None:
        self.assertEqual(self.node.dpkg.files("kubernetes-cni"), ["/opt", "/opt/cni/bin/portmap"])
        self.assertIsNone(self.node.dpkg.files("nothing"))

    def test_another_failure_is_an_error(self) -> None:
        with self.assertRaisesRegex(CommandFailed, "database is locked"):
            self.node.dpkg.packages("locked")


class RebootTest(SDKTestCase):
    """node.reboot(via=...): read the boot ID, call via(), wait for a new boot ID."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])
        self.answer("exec", Result(0, "", "", 0.0))
        ids = iter(["boot-1", *["boot-2"] * 10])
        self.answer("boot_id", lambda **_: next(ids))
        self.node = self.node_named("w1")

    def test_the_default_is_systemctl_reboot_over_ssh_with_sudo(self) -> None:
        boot = self.node.reboot()
        self.assertEqual(self.methods(), ["node_list", "boot_id", "exec", "boot_id"])
        self.assertEqual(self.calls[2][1]["cmd"][-2:], ["systemctl", "reboot"])
        self.assertTrue(self.calls[2][1]["sudo"])
        self.assertEqual((boot.old_boot_id, boot.new_boot_id), ("boot-1", "boot-2"))

    def test_via_starts_the_reboot_and_names_it_in_the_log(self) -> None:
        started: list[str] = []
        with self.assertLogs("ktest_api", "INFO") as logs:
            self.node.reboot(via=lambda: _power_cycle(self.node, started))
        self.assertEqual(started, ["w1"])
        self.assertEqual(self.methods(), ["node_list", "boot_id", "boot_id"])
        self.assertIn("<lambda>", logs.output[0])

    def test_a_failed_start_raises_and_does_not_wait(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "the BMC refused"):
            self.node.reboot(via=_refuse)
        self.assertEqual(self.methods(), ["node_list", "boot_id"])

    def test_no_new_boot_in_time_raises(self) -> None:
        self.answer("boot_id", "boot-1")
        with self.assertRaisesRegex(WaitTimeout, 'a new boot ID not reached .*"boot_id": "boot-1"'):
            self.node.reboot(via=_fail_never, timeout=0.01)

    def test_the_read_of_the_boot_id_ends_by_the_timeout(self) -> None:
        limits: list[float | None] = []
        with (
            mock.patch.object(self.node._ssh, "boot_id", side_effect=_BootIds(limits)),  # noqa: SLF001  # the SSH client
            self.assertRaises(WaitTimeout),
        ):
            self.node.reboot(via=_fail_never, timeout=0.5)
        self.assertGreater(len(limits), 1)
        self.assertTrue(all(r is not None and r <= 0.5 for r in limits[1:]), limits)

    def test_the_timeout_state_is_the_last_read(self) -> None:
        # R8: the old state gave the boot ID before the reboot, also when the last read failed.
        limits: list[float | None] = []
        with (
            mock.patch.object(self.node._ssh, "boot_id", side_effect=_BootIds(limits)),  # noqa: SLF001  # the SSH client
            self.assertRaises(WaitTimeout) as caught,
        ):
            self.node.reboot(via=_fail_never, timeout=0.01)
        state = caught.exception.result.state
        self.assertEqual(state, {"error": "ssh: connect to host w1: Connection refused", "down_seen": True})

    def test_default_reboot_start_uses_capped_deadline(self) -> None:
        seen: list[float | None] = []
        boots = iter(["boot-1", "boot-2"])
        self.answer("boot_id", lambda **_: next(boots))
        real_run = self.node._ssh.run  # noqa: SLF001  # check the deadline given to the SSH client

        def record(deadline: Deadline, *args: Any, **kwargs: Any) -> Any:
            seen.append(deadline.remaining())
            return real_run(deadline, *args, **kwargs)

        with mock.patch.object(self.node._ssh, "run", side_effect=record):  # noqa: SLF001
            self.node.reboot(timeout=5)
        self.assertEqual(len(seen), 1)
        self.assertIsNotNone(seen[0])
        self.assertLessEqual(seen[0] or 0, 5.0)

    def test_file_and_pull_share_one_deadline_across_steps(self) -> None:
        node = fake_platform(self.fake, Limits(allowed_file_paths=("/etc/*",))).node("w1")
        assert node is not None
        seen: list[Deadline] = []
        self.answer(
            "exec",
            lambda cmd, **_: (
                Result(0, "/etc/hostname\n", "", 0.0) if cmd[0] == "realpath" else Result(0, "ok\n", "", 0.0)
            ),
        )
        real_run = node._ssh.run  # noqa: SLF001  # check the shared deadline

        def record(deadline: Deadline, *args: Any, **kwargs: Any) -> Any:
            seen.append(deadline)
            return real_run(deadline, *args, **kwargs)

        with mock.patch.object(node._ssh, "run", side_effect=record):  # noqa: SLF001
            node.file("/etc/hostname", timeout=10)
        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0], seen[1])

        seen.clear()
        self.answer(
            "exec",
            lambda cmd, **_: (
                Result(0, "/etc/dir\n", "", 0.0)
                if cmd[0] == "realpath"
                else Result(1, "", "tar: failed", 0.0)
                if cmd[0] == "tar"
                else Result(0, "", "", 0.0)
            ),
        )
        with (
            mock.patch.object(node._ssh, "run", side_effect=record),  # noqa: SLF001
            self.assertRaises(CommandFailed),
        ):
            node.pull("/etc/dir", "/tmp/unused", timeout=10)
        self.assertEqual(len(seen), 3)
        self.assertIs(seen[0], seen[1])
        self.assertIs(seen[1], seen[2])

    def test_an_already_expired_deadline_does_not_spawn_ssh(self) -> None:
        for max_seconds in (None, 30.0):
            client = SSHClient(max_seconds=max_seconds)
            with (
                mock.patch("ktest_api._ssh.run_command") as run_cmd,
                self.assertRaises(WaitTimeout) as caught,
            ):
                client.run(Deadline(0), SiteNode("w1", "10.0.0.1"), ["true"], False)
            run_cmd.assert_not_called()
            self.assertEqual(caught.exception.result.elapsed, 0.0)
            self.assertIn("not sent", str(caught.exception.result.state))

    def test_reboot_elapsed_uses_monotonic_clock(self) -> None:
        self.answer("boot_id", "boot-1")
        wall = iter([1000.0, 0.0, 0.0])  # wall clock jumps backwards by 1000 s
        with (
            mock.patch("ktest_api.node.time.time", side_effect=lambda: next(wall, 0.0)),
            self.assertRaises(WaitTimeout) as caught,
        ):
            self.node.reboot(via=_fail_never, timeout=0.02)
        self.assertGreaterEqual(caught.exception.result.elapsed, 0.0)
        self.assertLess(caught.exception.result.elapsed, 1.0)


class _BootIds:
    """The boot_id of the SSH client in a reboot: the first read gives "boot-1". Each next read records the
    seconds of its deadline and fails: the node is down."""

    def __init__(self, limits: list[float | None]) -> None:
        self.limits = limits

    def __call__(self, deadline: Deadline, _node: object) -> str:
        self.limits.append(deadline.remaining())
        if len(self.limits) == 1:
            return "boot-1"
        raise Unreachable("ssh: connect to host w1: Connection refused")


def _run_here(cmd: str | list[str], **_: object) -> Result:
    """Run the command on this machine with sh."""
    done = subprocess.run(
        cmd if isinstance(cmd, list) else ["sh", "-c", cmd], capture_output=True, text=True, check=False
    )
    return Result(done.returncode, done.stdout, done.stderr, 0.0)


def _name_after(barrier: threading.Barrier, node: Node) -> str:
    barrier.wait()
    return node.name


def _fail_on_w1_and_extra(node: Node, finished: list[str]) -> None:
    if node.name in ("w1", "extra"):
        raise RuntimeError(node.name)
    finished.append(node.name)


def _down(**_: object) -> None:
    raise Unreachable("ssh: connect to host w1: Connection refused")


def _power_cycle(node: Node, started: list[str]) -> None:
    started.append(node.name)


def _fail_never() -> None:
    """A start that does nothing (the fake clients need no reboot)."""


def _refuse() -> None:
    raise RuntimeError("the BMC refused")


if __name__ == "__main__":
    unittest.main()
