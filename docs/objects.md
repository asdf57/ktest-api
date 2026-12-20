# The objects

Back to the [README](../README.md).

A part that a node has is an attribute of the node, with its own methods: `node.netns` (the host
network namespace), `node.cri` (the container runtime), `node.journal` (the systemd journal),
`node.systemd`, `node.dpkg` (the installed packages) and `node.inventory` (its entry in the Ansible
inventory). A `Node` is the machine over SSH. Its view in Kubernetes is `api.k8s.node(node)`.

Each object that ktest-api understands is a typed class (`Pod`, `Sandbox`, `Container`,
`Interface`, `Unit`, `Process`, ...). Use its fields first. Raw data is a plain `dict`: the
`.raw` field of a class, `k8s.get()` and `k8s.list()`, `result.json()`, `node.inventory.hostvars`
and `nodes.group_vars()`. Read raw data with `.get()`, not with `[]` chains, and check the
result: `pod.raw.get("spec", {}).get("nodeName")` gives `None` if a level is missing.
Each class that ktest-api builds from the output of a command or an API has `.raw`: the source as
it came (the JSON object, or the fields of the text line). A field that the class does not have yet
is always in `.raw`. `.raw` is not part of `==`, `hash()` or `repr()`. `Unit` and `JournalEntry` keep
only what was read; `raw=True` on `unit_timeline()`, `boot_timeline()` and `journal.entries()` reads
all properties or fields (more data).

- `api.nodes`, `api.node(name)`: the nodes. `node.run(cmd, sudo=..., cwd=...)`, `node.reboot(via=...)`,
  `node.journal.entries()`, `node.systemd.boot_timeline()`, `node.systemd.unit_timeline()` (every unit that started in
  this boot, in order, as `systemd-analyze plot`), `node.processes(comm)` (with the state and the
  command line), `node.netns.iptables(table)` (the rules by chain), `node.journal.boots()` (the boots
  in the journal, for `entries(boot=...)`), `node.journal.kernel_problems(boot)` (a short form of `entries()`
  for common kernel problems: hung tasks, OOM kills, Oops), `node.filesystems()` (size, use and inodes, as `df`),
  `node.certificate(path)` (the subject and the end date), `node.real_path(path)` (the path after the
  symlinks, or None), the network methods (`ktest_api.net`).
- `api.k8s.node(node)` and `api.k8s.nodes()`: the Node object of the API as a typed `K8sNode`, or
  `None` if the node is not in the cluster. It is the whole object, as `kubectl get node -o yaml`:
  `labels`, `annotations`, `unschedulable`, `taints`, `pod_cidrs`, `ready`, `conditions`
  (`{"Ready": "True", ...}`), `internal_ip`, `addresses`, `capacity` and `allocatable`
  (`{"pods": "110", ...}`), `boot_id`, `kubelet_version`, `kernel_version`, `container_runtime`, and
  `raw`. It has only fields that each Kubernetes version since 1.23 has. A field that the kubelet has
  not reported yet is empty. `api.k8s.pods(node=node)` gives the pods on a node.
  `api.k8s.cordon(node)` and `uncordon(node)` return a `Handle`.
- `api.k8s.logs(namespace, pod, container=None, tail=None, previous=False)`: the log of a container
  from the API, also the log before a restart.
- The inventory: `api.ansible.inventory()` gives each host as an `InventoryEntry` (`name`, `groups`,
  `hostvars`). `node.inventory.groups` and `node.inventory.hostvars` give the groups and the merged vars of one
  node, as a play sees them. `api.nodes.group(name)` gives the nodes of a group.
  `api.nodes.group_vars(name)` gives the vars of the group itself, as `group_vars/<name>.yml` and the
  inventory set them. The values are not rendered: `{{ ... }}` stays as text.
- The packages that dpkg installed on a node: `node.dpkg.packages()`, `node.dpkg.package(name)`,
  `node.dpkg.package_of(path)`, `node.dpkg.files(name)` (see [Installed packages on a node](packages.md)).
- `node.cri`: the container runtime, through crictl (`ktest_api.cri`). It works with each crictl
  version from v1.11 to v1.37. It also works when the API server is down.
  - Questions: `version()`, `sandboxes()`, `sandbox(pod)`, `containers(pod=...)`, `status(c)`,
    `inspect(c)`, `logs(c, tail=...)`, `images()`, `stats()`. `status()` gives the exit code, the
    reason and the times. `inspect()` gives an `Inspect`: the ID, the state and the pid, and `.raw`
    with the "info" of the runtime.
  - Actions: `stop(c)`, `remove(c)`, `stop_sandbox(s)`, `remove_sandbox(s)`, `exec(c, argv)`,
    `pull(image)`.
- `api.k8s`: `apply`, `get`, `list`, `pods`, `namespace`, `label`, `patch`,
  `delete`, `scale`, `cordon`, `uncordon`.
- Typed reads of `api.k8s`: `node(node)` and `nodes()` give `K8sNode`.
  `workload(kind, name, ns)` and `workloads(kind, ns, selector)` give a `Workload` (a Deployment,
  StatefulSet or DaemonSet): `desired`, `ready`, `updated`, `available` and `rolled_out`.
  `events(ns, object_name, warnings_only)` gives the `Event`s, oldest first.
- A `Pod` (from `api.k8s.pods(...)` or `pod(...)`): `name`, `namespace`, `node`, `phase`,
  `state`, `ready`, `restarts`, `ips` (the IP addresses from `status.podIPs`, IPv4 and IPv6) and
  `raw` (the full object). A `Pod` is data: it has no link to the nodes. `api.pod_netns(pod)` is
  the network namespace of the pod: `api.pod_netns(pod).interfaces()` and `.address_of()` read the
  addresses inside the pod.
- `api.wait`: `node_ready`, `pods_settled`, `new_boot`, `until`. A long wait writes a "still waiting"
  line each 60 seconds. `until(..., status=fn)` adds the return value of `fn()` to the line.
  `report_every="5s"` writes the line more often.
- `api.ansible.play(...)`: an Ansible play. `ktest_api.Ansible(inventory)` gives the same without a
  cluster.
- `ktest_api.net`: network namespaces and probes. `node.netns` is the host network namespace of a
  node, and `api.pod_netns(pod)` the namespace of a pod. `a.probe(b).run()` (two NetNS) pings from one
  namespace to another. `b.netns.at("eth0.100")` addresses one interface. When the target is a
  namespace, tcpdump in the target sees on which interface the pings arrive. Each
  version of tcpdump works. If a part of the probe cannot see its data (for example, tcpdump is not
  installed), `result.errors` and the evidence of `expect_path` tell why.
  `netns.tc(dev)` gives a `TcState` (`None` if the device does not exist): the `Qdisc`s and the `TcFilter`s (with their `TcAction`s and
  counters) of a device. `expect_qdisc()`, `expect_filter()` and `packets()` read it.
  `device.devlink_info()` and `device.devlink_params()` give a `DevlinkInfo` and `DevlinkParam`s.
- `ktest_api.registry`: files from container images. `ktest_api.deb`: files from Debian packages
  (both with no platform). `ktest_api.osb`, `ktest_api.shields` and `ktest_api.concourse`: clients for
  other systems.

An `expect_*` method returns an `Expectation`: a name, a result, the node and
the evidence. It records nothing. The program decides what to do with it.
