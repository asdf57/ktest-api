"""Tour: the basic operations on a node. It shows files and sysctls, systemd units, the API object
and the inventory vars of the node, one command on all nodes at the same time, and a change with an
undo.

    python3 demos/tour_node.py
"""

from lab import NODE, config

from ktest_api import Json, connect

with connect(config()) as api:
    node = api.node(NODE)

    # Files (sysctls are files under /proc/sys).
    print("ip_forward:", (node.file("/proc/sys/net/ipv4/ip_forward") or "?").strip())
    print("bridge-nf-call-iptables:", (node.file("/proc/sys/net/bridge/bridge-nf-call-iptables")
                                       or "module not loaded").strip())
    print("CNI configs:", node.run("ls /etc/cni/net.d", check=False).lines())
    print("has /etc/containerd/config.toml:", node.has_file("/etc/containerd/config.toml"))

    # The result of a command: rc, stdout, stderr, ok. With check=True, a failure raises CommandFailed.
    res = node.run("systemctl is-active kubelet containerd", check=False)
    print("units:", res.lines(), "rc", res.rc)

    # The node as the API has it, and as the inventory has it.
    obj = node.k8s_object() or Json()
    print("kubelet", obj.str("status", "nodeInfo", "kubeletVersion", default="?"), "| taints",
          [t.str("key") for t in obj.objs("spec", "taints")], "| groups", node.groups, "| ansible_host",
          node.hostvars.get("ansible_host"))

    # All nodes at the same time, one thread for each node. The results are in the order of the nodes.
    kernels = api.nodes.run(lambda n: n.run("uname -r", check=False).stdout.strip())
    print("kernels:", dict(zip([n.name for n in api.nodes], kernels)))

    # A change with its undo. The undo runs when the session closes, or now with .handle.undo().
    node.run("touch /run/ktest-tour", undo="rm -f /run/ktest-tour")
    print("marker while open:", node.has_file("/run/ktest-tour"))

with connect(config()) as api:
    print("marker after close:", api.node(NODE).has_file("/run/ktest-tour"))
