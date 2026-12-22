"""The raw flag: each public method that returns a class with .raw (also inside another result) takes
raw: bool = False. With raw=False, each .raw in the result is None. With raw=True, each .raw holds what
the source sent.

test_each_method_has_the_flag finds the methods by their return type. A new method with no flag, or
with no case in CASES, fails it. test_the_flag runs each case against the fake clients two times."""

import dataclasses
import inspect
import json
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from _fake import Fake
from test_contract import CLOCK, HEAD, IP_ADDR, NODES, Env, device, fake_platform, fixture_url, ok, osb, run, w1
from test_docs import public_functions

from ktest_api import (
    Pod,
    concourse,
    cri,
    deb,
    journal,
    kernel,
    kubernetes,
    net,
    node,
    shields,
    systemd,
)
from ktest_api import device as device_module
from ktest_api import osb as osb_module
from ktest_api.concourse import Build, Concourse
from ktest_api.device import Mlx
from ktest_api.kubernetes import Event, Health, K8sNode, KubeletConfig, NodeUsage, ServiceEndpoints, Workload
from ktest_api.shields import Shield, Shields

MODULES = (concourse, cri, deb, device_module, journal, kernel, kubernetes, net, node, osb_module, shields, systemd)
FIXTURES = Path(__file__).parent / "fixtures" / "crictl"
BEELINK = Path(__file__).parent / "fixtures" / "beelink"

__all__ = ["fixture_url"]  # the fixture "url" of test_contract: the local HTTP server

# Methods that return a class with .raw, but make no new object: they select objects that exist.
SELECTS = {"TcState.find": "selects the filters of the TcState, which has them already"}


def crictl(command: str) -> str:
    suffix = "txt" if command == "version" else "json"
    return (FIXTURES / f"containerd-2.3-v1.37.0-{command}.{suffix}").read_text()


def beelink(name: str) -> str:
    """A fixture of the node beelink: the output of a command."""
    return (BEELINK / name).read_text()


def beelink_first(name: str) -> dict[str, Any]:
    """The first object of a JSON fixture of the node beelink."""
    return json.loads(beelink(name))[0]


def first_item(command: str) -> dict[str, Any]:
    found = json.loads(crictl(command))
    return (found.get("items") or found.get("containers") or found.get("images") or found.get("stats"))[0]


# --- what the fakes send ----------------------------------------------------------------------------

POD_OBJ = {"metadata": {"name": "a", "namespace": "n", "uid": "u"}, "spec": {"nodeName": "w1"}, "status": {}}
RUNNING = {**POD_OBJ, "status": {"phase": "Running", "containerStatuses": [{"ready": True}]}}
NODE_OBJ = {"metadata": {"name": "w1"}, "spec": {}, "status": {}}
DEPLOY = {"kind": "Deployment", "metadata": {"name": "web", "namespace": "n"}, "spec": {"replicas": 1}}
EVENT = {"metadata": {"name": "e", "namespace": "n"}, "type": "Normal", "involvedObject": {"kind": "Pod"}}
NFT = json.loads((Path(__file__).parent / "fixtures" / "node" / "nft-kind-1.37.json").read_text())
CONFIGZ = json.loads((Path(__file__).parent / "fixtures" / "k8s" / "configz-1.23.json").read_text())
USAGE = json.loads((Path(__file__).parent / "fixtures" / "k8s" / "stats-summary-1.23.json").read_text())
SERVICE = json.loads((Path(__file__).parent / "fixtures" / "k8s" / "service-kube-dns-1.23.json").read_text())
SLICES = json.loads((Path(__file__).parent / "fixtures" / "k8s" / "endpointslices-kube-dns-1.23.json").read_text())
DIG = (Path(__file__).parent / "fixtures" / "node" / "dig-a-kind.yaml").read_text()
SHIELD = {"metadata": {"name": "s", "namespace": "n"}, "spec": {"protect": True}, "status": {"protected": True}}
LINK = json.loads(IP_ADDR)[0]
ENTRY = {"MESSAGE": "Oops: x", "__MONOTONIC_TIMESTAMP": "2000000", "__REALTIME_TIMESTAMP": "5000000"}
BOOTS = "-1 b0 Sun 2026-12-13 21:54:54 UTC Sun 2026-12-13 23:33:10 UTC\n"
UNIT = "Id=a.service\nActiveState=active\nInactiveExitTimestampMonotonic=1000000\n"
VF = {"vf": 0, "address": "aa:bb:cc:dd:ee:ff", "spoofchk": True}
DEVLINK_INFO = {"driver": "mlx5_core", "serial_number": "1"}
DEVLINK_PARAM = {"name": "flow_steering_mode", "type": "driver-specific", "values": [{"cmode": "runtime"}]}
QDISC = {"kind": "clsact", "handle": "ffff:", "parent": "ffff:fff1"}
ACTION = {"kind": "gact", "stats": {"bytes": 1}}
FILTER = {"kind": "flower", "protocol": "ip", "pref": 1, "options": {"handle": 1, "actions": [ACTION]}}
MOUNTINFO = "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw,errors=remount-ro\n"
DF = "Type 1B-blocks Used Avail Inodes IUsed Mounted on Filesystem\next4 10 5 5 100 1 / /dev/sda1\n"
X509 = "subject=CN = a\nissuer=CN = ca\nnotAfter=Jan  1 00:00:00 2030 GMT\n"
PS = "  10     1   500 Ss   kubelet         /usr/bin/kubelet --v=2\n"
RINGS = "Ring parameters for eth0:\nPre-set maximums:\nRX:\t8192\nCurrent hardware settings:\nRX:\t1024\n"
LIMITS_SOURCE = {"current": "1024", "max": "8192"}
CRICTL = {
    "crictl --version": ok("crictl version v1.37.0\n"),
    "crictl version": ok(crictl("version")),
    "crictl pods": ok(crictl("pods")),
    "crictl ps": ok(crictl("ps")),
    "crictl inspect": ok(crictl("inspect")),
    "crictl images": ok(crictl("images")),
    "crictl stats": ok(crictl("stats")),
    **CLOCK,
}


def sandbox_pod() -> Pod:
    """The pod of the first sandbox of the fixture."""
    meta = first_item("pods")["metadata"]
    return Pod.from_raw({"metadata": {"name": meta["name"], "namespace": meta["namespace"], "uid": meta["uid"]}})


def k8s(lists: Any = None, get: Any = None) -> dict[str, Any]:
    return {"k8s_list": lambda **_: lists or [], "k8s_get": lambda **_: get}


# The device behind eth0 of w1: the output of find (a path and its link target) and of grep (numa_node).
SYS = "/sys/class/net/eth0/device"
FIND = f"{SYS}\t../../../0000:3b:00.0\n{SYS}/subsystem\t../../bus/pci\n{SYS}/driver\t../mlx5_core\n"
PHYSFN = "/sys/bus/pci/devices/0000:3b:00.0/physfn"  # the PF of the VF device() of test_contract
NUMA = f"{SYS}/numa_node:0\n"
DEVICE_SOURCE = {
    "links": {SYS: "../../../0000:3b:00.0", f"{SYS}/subsystem": "../../bus/pci", f"{SYS}/driver": "../mlx5_core"},
    "numa_node": "0",
}
MSTCONFIG = "Configurations:  Default  Current  Next Boot\n*  SRIOV_EN  False(0)  True(1)  True(1)\n"


def nic(env: Env) -> Any:
    found = w1(env).netns.interface("eth0")
    assert found is not None
    return found


@dataclass(frozen=True)
class RawCase:
    """A call with raw=False or raw=True, the answers of the fakes, and the source: a value that one .raw
    in the result must be with raw=True (None: no check of the value)."""

    call: Callable[[Env, bool], Any]
    answers: Mapping[str, Any] = field(default_factory=dict)
    source: Any = None


CASES: dict[str, RawCase] = {
    # The container runtime
    "Cri.version": RawCase(lambda e, raw: w1(e).cri.version(raw=raw), run(CRICTL)),
    "Cri.sandboxes": RawCase(lambda e, raw: w1(e).cri.sandboxes(raw=raw), run(CRICTL), first_item("pods")),
    "Cri.sandbox": RawCase(lambda e, raw: w1(e).cri.sandbox(sandbox_pod(), raw=raw), run(CRICTL), first_item("pods")),
    "Cri.containers": RawCase(lambda e, raw: w1(e).cri.containers(raw=raw), run(CRICTL), first_item("ps")),
    "Cri.status": RawCase(lambda e, raw: w1(e).cri.status("c1", raw=raw), run(CRICTL), json.loads(crictl("inspect"))),
    "Cri.inspect": RawCase(lambda e, raw: w1(e).cri.inspect("c1", raw=raw), run(CRICTL), json.loads(crictl("inspect"))),
    "Cri.images": RawCase(lambda e, raw: w1(e).cri.images(raw=raw), run(CRICTL), first_item("images")),
    "Cri.stats": RawCase(lambda e, raw: w1(e).cri.stats(raw=raw), run(CRICTL), first_item("stats")),
    "parse_version": RawCase(lambda e, raw: cri.parse_version(crictl("version"), raw)),
    "parse_sandboxes": RawCase(lambda e, raw: cri.parse_sandboxes(crictl("pods"), 0.0, raw), {}, first_item("pods")),
    "parse_containers": RawCase(lambda e, raw: cri.parse_containers(crictl("ps"), 0.0, raw), {}, first_item("ps")),
    "parse_inspect": RawCase(lambda e, raw: cri.parse_inspect(crictl("inspect"), False, raw)),
    "parse_status": RawCase(lambda e, raw: cri.parse_status(crictl("inspect"), 0.0, raw)),
    "parse_images": RawCase(lambda e, raw: cri.parse_images(crictl("images"), raw), {}, first_item("images")),
    "parse_stats": RawCase(lambda e, raw: cri.parse_stats(crictl("stats"), raw), {}, first_item("stats")),
    # Packages
    "parse_installed": RawCase(lambda e, raw: deb.parse_installed("cni\t1.0\tamd64\tii\n", raw)),
    "Dpkg.packages": RawCase(
        lambda e, raw: w1(e).dpkg.packages(raw=raw), run({"dpkg-query": ok("cni\t1.0\tamd64\tii\n")})
    ),
    "Dpkg.package": RawCase(
        lambda e, raw: w1(e).dpkg.package("cni", raw=raw),
        run({"dpkg-query": ok("cni\t1.0\tamd64\tii\n")}),
        {"Package": "cni", "Version": "1.0", "Architecture": "amd64", "db:Status-Abbrev": "ii"},
    ),
    "parse_apt_history": RawCase(
        lambda e, raw: deb.parse_apt_history("Start-Date: 2026-12-01  10:00:00\n", raw=raw),
        {},
        {"Start-Date": "2026-12-01  10:00:00"},
    ),
    "Dpkg.history": RawCase(
        lambda e, raw: w1(e).dpkg.history(raw=raw),
        run({"find": ok("/var/log/apt/history.log\n"), "zcat": ok("Start-Date: 2026-12-01  10:00:00\n")}),
        {"Start-Date": "2026-12-01  10:00:00"},
    ),
    # Devices
    "parse_devlink_info": RawCase(lambda e, raw: device_module.parse_devlink_info(DEVLINK_INFO, raw), {}, DEVLINK_INFO),
    "parse_devlink_param": RawCase(
        lambda e, raw: device_module.parse_devlink_param(DEVLINK_PARAM, raw), {}, DEVLINK_PARAM
    ),
    "Device.vfs": RawCase(
        lambda e, raw: device(e, "pf").vfs(raw=raw),
        run(
            {
                "ls -1": ok("eth0\n"),
                "find": ok("virtfn0\t../0000:3b:00.2\n"),
                "ip -j": ok(json.dumps([{"vfinfo_list": [VF]}])),
            }
        ),
        VF,
    ),
    "Device.devlink_info": RawCase(
        lambda e, raw: device(e, "pf").devlink_info(raw=raw),
        run(
            {
                "dev show": ok('{"dev": {"pci/0000:3b:00.0": {}}}'),
                "dev info": ok(json.dumps({"info": {"pci/0000:3b:00.0": DEVLINK_INFO}})),
            }
        ),
        DEVLINK_INFO,
    ),
    "Device.devlink_params": RawCase(
        lambda e, raw: device(e, "pf").devlink_params(raw=raw),
        run(
            {
                "dev show": ok('{"dev": {"pci/0000:3b:00.0": {}}}'),
                "param show": ok(json.dumps({"param": {"pci/0000:3b:00.0": [DEVLINK_PARAM]}})),
            }
        ),
        DEVLINK_PARAM,
    ),
    "Node.devices": RawCase(
        lambda e, raw: w1(e).devices(raw=raw),
        run({"ls -1": ok("eth0\n"), "find": ok(FIND), "grep": ok(NUMA)}),
        DEVICE_SOURCE,
    ),
    "Interface.device": RawCase(
        lambda e, raw: nic(e).device(raw=raw),
        run({"ip -j": ok(IP_ADDR), "find": ok(FIND), "grep": ok(NUMA)}),
        DEVICE_SOURCE,
    ),
    "device_at": RawCase(
        lambda e, raw: device_module.device_at(w1(e), SYS, raw), run({"find": ok(FIND), "grep": ok(NUMA)})
    ),
    "read_devices": RawCase(
        lambda e, raw: device_module.read_devices(w1(e), [SYS], raw), run({"find": ok(FIND), "grep": ok(NUMA)})
    ),
    "parse_devices": RawCase(
        lambda e, raw: device_module.parse_devices(w1(e), [SYS], FIND, NUMA, raw), {}, DEVICE_SOURCE
    ),
    "Device.pf": RawCase(
        lambda e, raw: device(e, "vf").pf(raw=raw),
        run({"find": ok(FIND.replace(SYS, PHYSFN)), "grep": ok(NUMA.replace(SYS, PHYSFN))}),
    ),
    "Device.vf_count": RawCase(
        lambda e, raw: device(e, "pf").vf_count(raw=raw),
        run({"cat": ok("8\n64\n")}),
        {"sriov_numvfs": "8", "sriov_totalvfs": "64"},
    ),
    "Mlx.config": RawCase(
        lambda e, raw: Mlx(w1(e), "0000:3b:00.0").config(raw=raw),
        run({"mstconfig": ok(MSTCONFIG)}),
        "*  SRIOV_EN  False(0)  True(1)  True(1)",
    ),
    "parse_mstconfig": RawCase(lambda e, raw: device_module.parse_mstconfig(MSTCONFIG, raw)),
    "Mlx.firmware": RawCase(
        lambda e, raw: Mlx(w1(e), "0000:3b:00.0").firmware(raw=raw),
        run({"mstflint": ok("FW Version: 1.2.3\nPSID: MT_1\n")}),
        {"FW Version": "1.2.3", "PSID": "MT_1"},
    ),
    # The journal
    "parse_journal_boots": RawCase(lambda e, raw: journal.parse_journal_boots(BOOTS, raw)),
    "NodeJournal.boots": RawCase(lambda e, raw: w1(e).journal.boots(raw=raw), run({"list-boots": ok(BOOTS)})),
    "NodeJournal.entries": RawCase(
        lambda e, raw: w1(e).journal.entries(raw=raw), run({"journalctl": ok(json.dumps(ENTRY) + "\n")}), ENTRY
    ),
    "NodeJournal.kernel_problems": RawCase(
        lambda e, raw: w1(e).journal.kernel_problems(raw=raw), run({"journalctl": ok(json.dumps(ENTRY) + "\n")}), ENTRY
    ),
    # Kubernetes
    "K8sNode.from_raw": RawCase(lambda e, raw: K8sNode.from_raw(NODE_OBJ, raw), {}, NODE_OBJ),
    "Workload.from_raw": RawCase(lambda e, raw: Workload.from_raw(DEPLOY, raw), {}, DEPLOY),
    "Event.from_raw": RawCase(lambda e, raw: Event.from_raw(EVENT, raw), {}, EVENT),
    "Pod.from_raw": RawCase(lambda e, raw: Pod.from_raw(POD_OBJ, raw), {}, POD_OBJ),
    "Kubernetes.pod": RawCase(lambda e, raw: e.p.k8s.pod("n", "a", raw=raw), k8s(get=POD_OBJ), POD_OBJ),
    "Kubernetes.pods": RawCase(lambda e, raw: e.p.k8s.pods("n", raw=raw), k8s([POD_OBJ]), POD_OBJ),
    "Kubernetes.running_pods": RawCase(
        lambda e, raw: e.p.k8s.running_pods("n", raw=raw),
        k8s([RUNNING]),
        RUNNING,
    ),
    "Kubernetes.node": RawCase(lambda e, raw: e.p.k8s.node("w1", raw=raw), k8s(get=NODE_OBJ), NODE_OBJ),
    "NodeUsage.from_raw": RawCase(lambda e, raw: NodeUsage.from_raw(USAGE, raw), {}, USAGE),
    "Kubernetes.usage": RawCase(lambda e, raw: e.p.k8s.usage("w1", raw=raw), {"k8s_node_proxy": USAGE}, USAGE),
    "ServiceEndpoints.from_raw": RawCase(
        lambda e, raw: ServiceEndpoints.from_raw(SERVICE, SLICES["items"], raw),
        {},
        {"service": SERVICE, "endpointslices": SLICES["items"]},
    ),
    "Kubernetes.service_endpoints": RawCase(
        lambda e, raw: e.p.k8s.service_endpoints("kube-system", "kube-dns", raw=raw), k8s(SLICES["items"], SERVICE)
    ),
    "Health.from_raw": RawCase(lambda e, raw: Health.from_raw(True, "[+]ping ok\n", True, "[+]ping ok\n", raw)),
    "Kubernetes.health": RawCase(lambda e, raw: e.p.k8s.health(raw=raw)),
    "KubeletConfig.from_raw": RawCase(lambda e, raw: KubeletConfig.from_raw("w1", CONFIGZ, raw), {}, CONFIGZ),
    "Kubernetes.kubelet_config": RawCase(
        lambda e, raw: e.p.k8s.kubelet_config("w1", raw=raw), {"k8s_node_proxy": CONFIGZ}, CONFIGZ
    ),
    "Kubernetes.nodes": RawCase(lambda e, raw: e.p.k8s.nodes(raw=raw), k8s([NODE_OBJ]), NODE_OBJ),
    "Kubernetes.workload": RawCase(
        lambda e, raw: e.p.k8s.workload("Deployment", "web", "n", raw=raw), k8s(get=DEPLOY), DEPLOY
    ),
    "Kubernetes.workloads": RawCase(lambda e, raw: e.p.k8s.workloads("Deployment", raw=raw), k8s([DEPLOY]), DEPLOY),
    "Kubernetes.events": RawCase(lambda e, raw: e.p.k8s.events(raw=raw), k8s([EVENT]), EVENT),
    "Shield.from_raw": RawCase(lambda e, raw: Shield.from_raw(SHIELD, raw), {}, SHIELD),
    "Shields.shields": RawCase(lambda e, raw: Shields(e.p.k8s).shields(raw=raw), k8s([SHIELD]), SHIELD),
    "Shields.pods": RawCase(lambda e, raw: Shields(e.p.k8s).pods(raw=raw), k8s([POD_OBJ]), POD_OBJ),
    # Network
    "NetNS.interfaces": RawCase(lambda e, raw: w1(e).netns.interfaces(raw=raw), run({"ip -j": ok(IP_ADDR)}), LINK),
    "NetNS.interface": RawCase(
        lambda e, raw: w1(e).netns.interface("eth0", raw=raw), run({"ip -j": ok(IP_ADDR)}), LINK
    ),
    "Interface.driver": RawCase(
        lambda e, raw: nic(e).driver(raw=raw),
        run({"ip -j": ok(IP_ADDR), "ethtool": ok("driver: veth\nversion: 1.0\n")}),
        {"driver": "veth", "version": "1.0"},
    ),
    "Interface.link": RawCase(
        lambda e, raw: nic(e).link(raw=raw),
        run({"ip -j": ok(IP_ADDR), "ethtool": ok("Settings for eth0:\n\tLink detected: yes\n")}),
    ),
    "Interface.features": RawCase(
        lambda e, raw: nic(e).features(raw=raw),
        run({"ip -j": ok(IP_ADDR), "ethtool": ok("Features for eth0:\nrx-checksumming: on\n")}),
        {"rx-checksumming": "on"},
    ),
    "Interface.stats": RawCase(
        lambda e, raw: nic(e).stats(raw=raw),
        run({"ip -j -d addr": ok(IP_ADDR), "ip -j -s": ok(beelink("link-stats-enp1s0.json")), "ethtool": ok("")}),
    ),
    "Interface.rings": RawCase(
        lambda e, raw: nic(e).rings(raw=raw), run({"ip -j": ok(IP_ADDR), "ethtool": ok(RINGS)}), LIMITS_SOURCE
    ),
    "Interface.channels": RawCase(
        lambda e, raw: nic(e).channels(raw=raw), run({"ip -j": ok(IP_ADDR), "ethtool": ok(RINGS)}), LIMITS_SOURCE
    ),
    "NetNS.sockets": RawCase(
        lambda e, raw: w1(e).netns.sockets(raw=raw),
        run({"ss -H": ok(beelink("ss.txt"))}),
        beelink("ss.txt").splitlines()[0],
    ),
    "NetNS.routes": RawCase(
        lambda e, raw: w1(e).netns.routes(raw=raw),
        run({"ip -j route": ok(beelink("route.json"))}),
        beelink_first("route.json"),
    ),
    "NetNS.route_rules": RawCase(
        lambda e, raw: w1(e).netns.route_rules(raw=raw),
        run({"ip -j rule": ok(beelink("rule.json"))}),
        beelink_first("rule.json"),
    ),
    "NetNS.fdb": RawCase(
        lambda e, raw: w1(e).netns.fdb("flannel.1", raw=raw),
        run({"bridge": ok(beelink("fdb-flannel.json"))}),
        beelink_first("fdb-flannel.json"),
    ),
    "NetNS.neighbors": RawCase(
        lambda e, raw: w1(e).netns.neighbors(raw=raw),
        run({"ip -j neigh": ok(beelink("neigh.json"))}),
        beelink_first("neigh.json"),
    ),
    "NetNS.dns": RawCase(
        lambda e, raw: w1(e).netns.dns("kubernetes.default.svc.cluster.local", raw=raw),
        run({"dig": ok(DIG)}),
        yaml.safe_load(DIG)[-1],
    ),
    "Concourse.builds": RawCase(
        lambda e, raw: Concourse(f"http://{e.url}/found", "u", "p", timeout=5).builds("p", "j", raw=raw)
    ),
    "Build.from_raw": RawCase(lambda e, raw: Build.from_raw({"id": 1}, raw), {}, {"id": 1}),
    "NetNS.nftables": RawCase(lambda e, raw: w1(e).netns.nftables(raw=raw), run({"nft -j": ok(json.dumps(NFT))}), NFT),
    "NftRuleset.from_raw": RawCase(lambda e, raw: net.NftRuleset.from_raw(NFT, raw), {}, NFT),
    "NetNS.tc": RawCase(
        lambda e, raw: w1(e).netns.tc("eth0", raw=raw),
        run({"qdisc show": ok(json.dumps([QDISC])), "filter show": ok(json.dumps([FILTER]))}),
        QDISC,
    ),
    "parse_qdisc": RawCase(lambda e, raw: net.parse_qdisc(QDISC, raw), {}, QDISC),
    "parse_filter": RawCase(lambda e, raw: net.parse_filter(FILTER, "ingress", raw), {}, FILTER),
    # The node
    "parse_cmdline": RawCase(lambda e, raw: node.parse_cmdline("ro quiet\n", raw), {}, "ro quiet"),
    "parse_df": RawCase(lambda e, raw: node.parse_df(DF, raw)),
    "parse_x509": RawCase(lambda e, raw: node.parse_x509("/c", X509, raw)),
    "Node.facts": RawCase(
        lambda e, raw: w1(e).facts(raw=raw),
        run(
            {
                "uname": ok(beelink("uname.txt")),
                "grep -H": ok(beelink("grep.txt")),
                "lscpu": ok(beelink("lscpu.json")),
                "timedatectl show": ok(beelink("timedatectl-show.txt")),
                "timesync-status": ok(beelink("timesync-status.txt")),
            }
        ),
    ),
    "Node.conntrack": RawCase(
        lambda e, raw: w1(e).conntrack(raw=raw),
        run({"grep": ok(beelink("conntrack.txt"))}),
    ),
    "parse_conntrack": RawCase(
        lambda e, raw: kernel.parse_conntrack({kernel.CONNTRACK_COUNT: ["1"], kernel.CONNTRACK_MAX: ["2"]}, raw)
    ),
    "Node.kernel_modules": RawCase(
        lambda e, raw: w1(e).kernel_modules(raw=raw),
        run({"/proc/modules": ok(beelink("modules.txt"))}),
        beelink("modules.txt").splitlines()[0],
    ),
    "parse_modules": RawCase(
        lambda e, raw: kernel.parse_modules(beelink("modules.txt"), raw), {}, beelink("modules.txt").splitlines()[0]
    ),
    "Node.kernel_cmdline": RawCase(
        lambda e, raw: w1(e).kernel_cmdline(raw=raw), run({"/proc/cmdline": ok("ro quiet\n")}), "ro quiet"
    ),
    "Node.processes": RawCase(lambda e, raw: w1(e).processes("kubelet", raw=raw), run({"ps -eo": ok(PS)})),
    "Node.cni_configs": RawCase(
        lambda e, raw: w1(e).cni_configs(raw=raw),
        run({"find -L": ok("05-a.conf\n"), "cat": ok('{"name": "a", "type": "bridge"}')}),
        {"name": "a", "type": "bridge"},
    ),
    "Node.mounts": RawCase(lambda e, raw: w1(e).mounts(raw=raw), run({"mountinfo": ok(MOUNTINFO)})),
    "Node.filesystems": RawCase(lambda e, raw: w1(e).filesystems(raw=raw), run({"df -B1": ok(DF)})),
    "Node.certificate": RawCase(
        lambda e, raw: w1(e).certificate("/c", raw=raw),
        run({"openssl": ok(X509)}),
        {"subject": "CN = a", "issuer": "CN = ca", "notAfter": "Jan  1 00:00:00 2030 GMT"},
    ),
    "Osb.entry": RawCase(
        lambda e, raw: osb(e, "found").entry(w1(e), raw=raw), {}, {"lom": "10.0.40.12", "path": "/found/nodes/w1"}
    ),
    # systemd
    "Systemd.unit_timeline": RawCase(
        lambda e, raw: w1(e).systemd.unit_timeline(raw=raw),
        run({"list-units": ok("a.service loaded active running A\n"), "-- a.service": ok(UNIT)}),
        {"Id": "a.service", "ActiveState": "active", "InactiveExitTimestampMonotonic": "1000000"},
    ),
    "Systemd.unit": RawCase(
        lambda e, raw: w1(e).systemd.unit("kubelet", raw=raw),
        run({"-- kubelet": ok(beelink("systemctl-show-kubelet.txt"))}),
    ),
    "Systemd.boot_timeline": RawCase(
        lambda e, raw: w1(e).systemd.boot_timeline(units=["a.service"], raw=raw),
        run({"random/boot_id": HEAD, "-- a.service": ok(UNIT)}),
        {"Id": "a.service", "ActiveState": "active", "InactiveExitTimestampMonotonic": "1000000"},
    ),
}


# --- the methods with raw data ------------------------------------------------------------------------


def raw_classes() -> set[str]:
    """The names of the classes with .raw, and of the classes that hold one of them in a field."""
    fields: dict[str, dict[str, str]] = {
        obj.__name__: {f.name: str(f.type) for f in dataclasses.fields(obj)}
        for module in MODULES
        for obj in vars(module).values()
        if inspect.isclass(obj) and dataclasses.is_dataclass(obj) and obj.__module__.startswith("ktest_api")
    }
    found = {name for name, types in fields.items() if "raw" in types}
    while True:
        pattern = re.compile(r"\b(" + "|".join(sorted(found)) + r")\b")
        holders = {
            name
            for name, types in fields.items()
            if name not in found and any(pattern.search(t) for f, t in types.items() if f not in ("netns", "node"))
        }
        if not holders:
            return found
        found |= holders


def module_functions() -> Iterator[tuple[str, Callable[..., Any]]]:
    """The public functions of the modules with raw data, also the ones that ktest_api does not export."""
    for module in MODULES:
        for name, obj in vars(module).items():
            if inspect.isfunction(obj) and obj.__module__ == module.__name__ and not name.startswith("_"):
                yield name, obj


def methods_with_raw_data() -> dict[str, Callable[..., Any]]:
    """Each public function and method whose return type names a class with raw data."""
    pattern = re.compile(r"\b(" + "|".join(sorted(raw_classes())) + r")\b")
    found = {}
    for name, fn in [*((n, f) for n, f, _ in public_functions()), *module_functions()]:
        if pattern.search(str(inspect.signature(fn).return_annotation)):
            found[name] = fn
    return found


def test_each_method_has_the_flag() -> None:
    methods = methods_with_raw_data()
    wrong = []
    for name, fn in sorted(methods.items()):
        if name in SELECTS:
            continue
        param = inspect.signature(fn).parameters.get("raw")
        if param is None or param.default is not False or param.annotation not in (bool, "bool"):
            wrong.append(f"{name}: no parameter raw: bool = False")
        if name not in CASES:
            wrong.append(f"{name}: no case in CASES")
    assert not wrong, wrong
    assert sorted(set(CASES) - set(methods)) == [], "cases for methods that do not return raw data"
    assert len(methods) >= 60


# --- the behavior -------------------------------------------------------------------------------------


def raws(value: Any, seen: set[int]) -> Iterator[Any]:
    """The .raw of each object in the result, also inside lists, dicts and other objects. A field that
    refers back to a node or a namespace is not followed."""
    if id(value) in seen:
        return
    seen.add(id(value))
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from raws(item, seen)
    elif isinstance(value, dict):
        for item in value.values():
            yield from raws(item, seen)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        names = [f.name for f in dataclasses.fields(value)]
        if "raw" in names:
            yield value.raw
        for name in names:
            if name not in ("raw", "netns", "node", "probe"):
                yield from raws(getattr(value, name), seen)


def call(case: RawCase, raw: bool, url: str) -> Any:
    fake = Fake()
    fake.answers["node_list"] = lambda **_: NODES
    for method, value in case.answers.items():
        fake.answers[method] = value if callable(value) else (lambda v=value, **_: v)
    return case.call(Env(fake_platform(fake), url), raw)


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_flag(name: str, url: str) -> None:
    case = CASES[name]
    without = list(raws(call(case, False, url), set()))
    assert without, f"{name}: the result has no object with .raw"
    assert all(r is None for r in without), f"{name}: .raw is not None with raw=False: {without}"
    found = list(raws(call(case, True, url), set()))
    assert len(found) == len(without)
    assert all(r is not None for r in found), f"{name}: .raw is None with raw=True: {found}"
    assert all(isinstance(r, (dict, str)) for r in found), found
    if case.source is not None:
        assert case.source in found, f"{name}: no .raw is the source: {found}"
