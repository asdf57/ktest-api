"""Tour: the basic operations on a node. It shows files and sysctls, systemd units, the API object
and the inventory vars of the node, one command on all nodes at the same time, and a change that the
demo removes itself.

    python demos/tour_node.py
"""

import logging
import os
import time

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("tour_node")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")

        # Files (sysctls are files under /proc/sys).
        log.info("ip_forward: %s", (node.file("/proc/sys/net/ipv4/ip_forward") or "?").strip())
        log.info(
            "bridge-nf-call-iptables: %s",
            (node.file("/proc/sys/net/bridge/bridge-nf-call-iptables") or "module not loaded").strip(),
        )
        log.info("CNI configs: %s", node.run("ls /etc/cni/net.d", check=False).lines())
        log.info("has /etc/containerd/config.toml: %s", node.has_file("/etc/containerd/config.toml"))
        log.info("/etc/resolv.conf is %s", node.real_path("/etc/resolv.conf"))  # the path after the symlinks

        # The result of a command: rc, stdout, stderr, ok. With check=True, a failure raises CommandFailed.
        res = node.run("systemctl is-active kubelet containerd", check=False)
        log.info("units: %s rc %d", res.lines(), res.rc)

        # The node as the API has it (a typed K8sNode, .raw for the whole object), and as the
        # inventory has it.
        status = api.k8s.node(node)
        taints = status.raw.get("spec", {}).get("taints", []) if status else []
        log.info(
            "kubelet %s | taints %s | groups %s | ansible_host %s",
            status.kubelet_version if status else "?",
            [t.get("key") for t in taints],
            node.inventory.groups,
            node.inventory.hostvars.get("ansible_host"),
        )

        # Diagnostics: the boots in the journal, the disks, and a certificate with its end date.
        for boot in node.journal.boots()[-3:]:
            first, last = (time.strftime("%Y-%m-%d %H:%M", time.gmtime(t)) for t in (boot.first_entry, boot.last_entry))
            log.info("boot %3d %s %s .. %s UTC", boot.index, boot.boot_id[:8], first, last)
        for fs in node.filesystems():
            if fs.kind not in ("tmpfs", "overlay", "devtmpfs"):
                log.info("disk %s: %s, %d%% used", fs.mount, fs.kind, fs.used * 100 // max(fs.size, 1))
        cert = node.certificate("/etc/kubernetes/pki/ca.crt")
        if cert:
            log.info("ca.crt: %s, ends %s", cert.subject, time.strftime("%Y-%m-%d", time.gmtime(cert.not_after)))
        else:
            log.info("ca.crt: not on this node")

        # The vars of the group "all" itself, before a host replaces them.
        log.info("group_vars(all): %s", sorted(api.nodes.group_vars("all") or {}))

        # All nodes at the same time, one thread for each node. The results are in the order of the nodes.
        kernels = api.nodes.run(lambda n: n.run("uname -r", check=False).stdout.strip())
        log.info("kernels: %s", dict(zip([n.name for n in api.nodes], kernels)))

        # A command runs as the SSH user. sudo=True runs it as root. Nothing is undone by itself: the
        # demo removes its file.
        node.run("touch /run/ktest-tour", sudo=True)
        log.info("marker: %s", node.has_file("/run/ktest-tour"))
        node.run("rm -f /run/ktest-tour", sudo=True)
        log.info("marker after rm: %s", node.has_file("/run/ktest-tour"))


if __name__ == "__main__":
    main()
