"""Tour: the basic operations on a node. It shows files and sysctls, systemd units, the API object
and the inventory vars of the node, one command on all nodes at the same time, and a change that the
demo removes itself.

    python3 demos/tour_node.py
"""

from lab import NODE, config

from ktest_api import Json, connect

with connect(config()) as api:
    node = api.node(NODE)

    # Files (sysctls are files under /proc/sys).
    print("ip_forward:", (node.file("/proc/sys/net/ipv4/ip_forward") or "?").strip())
    print(
        "bridge-nf-call-iptables:",
        (node.file("/proc/sys/net/bridge/bridge-nf-call-iptables") or "module not loaded").strip(),
    )
    print("CNI configs:", node.run("ls /etc/cni/net.d", check=False).lines())
    print("has /etc/containerd/config.toml:", node.has_file("/etc/containerd/config.toml"))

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
        node.groups,
        "| ansible_host",
        node.hostvars.get("ansible_host"),
    )

    # Diagnostics: the boots in the journal, the disks, and a certificate with its end date.
    for boot in node.boots()[-3:]:
        print(f"boot {boot.index:3d} {boot.id[:8]} {boot.first} .. {boot.last}")
    for fs in node.filesystems():
        if fs.type not in ("tmpfs", "overlay", "devtmpfs"):
            print(f"disk {fs.mount}: {fs.type}, {fs.used * 100 // max(fs.size, 1)}% used")
    cert = node.certificate("/etc/kubernetes/pki/ca.crt")
    print("ca.crt:", f"{cert.subject}, ends {cert.not_after:%Y-%m-%d}" if cert else "not on this node")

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
