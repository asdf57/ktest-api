"""Tour: the basic operations on a node. It shows files and sysctls, systemd units, the API object
and the inventory vars of the node, one command on all nodes at the same time, and a change that the
demo removes itself.

    python3 demos/tour_node.py
"""

import time

from lab import NODE, session

from ktest_api import Json

with session() as api:
    node = api.node(NODE)

    # Files (sysctls are files under /proc/sys).
    print("ip_forward:", (node.file("/proc/sys/net/ipv4/ip_forward") or "?").strip())
    print(
        "bridge-nf-call-iptables:",
        (node.file("/proc/sys/net/bridge/bridge-nf-call-iptables") or "module not loaded").strip(),
    )
    print("CNI configs:", node.run("ls /etc/cni/net.d", check=False).lines())
    print("has /etc/containerd/config.toml:", node.has_file("/etc/containerd/config.toml"))
    print("/etc/resolv.conf is", node.real_path("/etc/resolv.conf"))  # the path after the symlinks

    # The result of a command: rc, stdout, stderr, ok. With check=True, a failure raises CommandFailed.
    res = node.run("systemctl is-active kubelet containerd", check=False)
    print("units:", res.lines(), "rc", res.rc)

    # The node as the API has it, and as the inventory has it.
    obj = node.k8s_object() or Json()
    print(
        "kubelet",
        obj.str("status", "nodeInfo", "kubeletVersion", default="?"),
        "| taints",
        [t.str("key") for t in obj.objs("spec", "taints")],
        "| groups",
        node.inventory.groups,
        "| ansible_host",
        node.inventory.hostvars.get("ansible_host"),
    )

    # Diagnostics: the boots in the journal, the disks, and a certificate with its end date.
    for boot in node.journal.boots()[-3:]:
        first, last = (time.strftime("%Y-%m-%d %H:%M", time.gmtime(t)) for t in (boot.first_entry, boot.last_entry))
        print(f"boot {boot.index:3d} {boot.boot_id[:8]} {first} .. {last} UTC")
    for fs in node.filesystems():
        if fs.kind not in ("tmpfs", "overlay", "devtmpfs"):
            print(f"disk {fs.mount}: {fs.kind}, {fs.used * 100 // max(fs.size, 1)}% used")
    cert = node.certificate("/etc/kubernetes/pki/ca.crt")
    ends = time.strftime("%Y-%m-%d", time.gmtime(cert.not_after)) if cert else ""
    print("ca.crt:", f"{cert.subject}, ends {ends}" if cert else "not on this node")

    # The vars of the group "all" itself, before a host replaces them.
    print("group_vars(all):", sorted(api.nodes.group_vars("all") or {}))

    # All nodes at the same time, one thread for each node. The results are in the order of the nodes.
    kernels = api.nodes.run(lambda n: n.run("uname -r", check=False).stdout.strip())
    print("kernels:", dict(zip([n.name for n in api.nodes], kernels)))

    # A command runs as the SSH user. sudo=True runs it as root. Nothing is undone by itself: the demo
    # removes its file.
    node.run("touch /run/ktest-tour", sudo=True)
    print("marker:", node.has_file("/run/ktest-tour"))
    node.run("rm -f /run/ktest-tour", sudo=True)
    print("marker after rm:", node.has_file("/run/ktest-tour"))
