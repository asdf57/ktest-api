# Demos

Back to the [README](../README.md).

`demos/` has short programs.

- Each demo is a complete example in one file.
- It makes its own client in its code: a `Platform`, `Nodes`, or a client for another system.
- It reports with a logger (`logging`), not with `print`.
- The log lines of ktest-api (the logger `ktest_api`) show in the same output.
- Most demos set the logger `httpx` to `WARNING`.
- A demo has no command-line options.
  `pod_dns.py` is the exception: it takes an optional namespace.

Run a demo from the root of the checkout, for example `uv run python demos/tour_node.py`.

## Settings

`Platform()` gets the inventory, the SSH key and the kubeconfig from the environment.
The other settings are constants at the top of each demo.
Their defaults are for the reboot lab.

Set these environment variables:

- `KTEST_INVENTORY`: the Ansible inventory. `Platform` and `Nodes` read it.
- `KTEST_SSH_KEY`: the SSH key. `Platform` and `Nodes` read it. Without it, SSH uses the agent.
- `KTEST_KUBECONFIG`: the kubeconfig. `Platform` and `Kubernetes` read it.
- `KTEST_NODE`: the node that the demo uses.
- `KTEST_REBOOT_COMMAND`: a reboot command on this machine (only `reboot.py` and
  `reboot_timeline.py`).
  The command gets `KTEST_NODE` and `KTEST_BOOT_ID` in its environment.
  If it is not set, the demo uses the operator script of the lab.
  If that script does not exist, the demo uses the default of `node.reboot()` (see [Reboots](reboots.md)).
- `CONCOURSE_URL`, `CONCOURSE_USER`, `CONCOURSE_PASSWORD`, `CONCOURSE_TEAM`, `CONCOURSE_PIPELINE`,
  `CONCOURSE_JOB`, `CONCOURSE_BUILD`, `CONCOURSE_ATTEMPT`: the build for `concourse_log.py`, and the job for
  `ci_builds.py`.

## The demos

These demos change nothing:

| Demo | Shows |
|---|---|
| `tour_network.py` | the interfaces, the routes, the policy rules, the listening sockets, iptables and tc of a node |
| `tour_containers.py` | the containers of a node (`node.cri`) against the pods of the API |
| `journal.py` | journal entries with filters |
| `node_report.py` | a report of a node, from SSH and the API together |
| `boot_story.py` | the milestones of a boot, and the errors of kubelet by source |
| `unit_state.py` | the state of some units of each node: active or not, the restarts and the exit of the main process (`systemd.unit()`) |
| `unit_timeline.py` | each unit that started in this boot, in the order of its start |
| `node_facts.py` | the facts of each node (`node.facts()`: the OS, the CPUs, the memory, the clock), the API and the journal |
| `node_usage.py` | the CPU and the memory of each node and its busiest pods (`k8s.usage()`), with the allocatable values of the API |
| `api_health.py` | the health of the API server: readyz, livez and each check that fails (`k8s.health()`) |
| `kubelet_config.py` | the kubelet configuration of each node, and the fields that are not the same on all nodes (`k8s.kubelet_config()`) |
| `pods_ready.py` | a wait until the DNS pods are ready (`wait.pods_ready()`), and one pod by its name (`k8s.pod()`) |
| `service_endpoints.py` | the Services of a namespace and their endpoints that are not ready (`k8s.service_endpoints()`) |
| `vxlan.py` | the VXLAN interfaces of each node, their FDB and their neighbor entries |
| `pod_dns.py` | a DNS query from a pod on each node, for a name that exists and a name that does not exist (`netns.dns()`; the nodes need dig) |
| `link_stats.py` | the interfaces of each node that count a drop or an error, from the kernel and the driver (`Interface.stats()`) |
| `nic.py` | the interfaces and devices of a node: ethtool, SR-IOV, devlink, Mellanox |
| `mellanox.py` | each Mellanox device of each node: PCI, SR-IOV, devlink, firmware, firmware settings (mstconfig), and the count of cards, PFs and VFs (`Nodes`; mstconfig takes about 4 s for each card) |
| `kernel_state.py` | the connection tracking table, the loaded modules and some sysctls of each node (`node.conntrack()`, `node.kernel_modules()`, `node.sysctl()`) |
| `nftables.py` | the nftables tables, the base chains and the busiest rules of each node (`netns.nftables()`) |
| `cni_configs.py` | the CNI configuration files of each node, the file that the container runtime uses, and its plugins (`node.cni_configs()`) |
| `mounts.py` | the mounts of each node by filesystem type, the bind mounts, and a test for a mount over one path (`node.mounts()`) |
| `kernel_cmdline.py` | the kernel command line, its iommu parameters and the cgroup version of each node (`Nodes`) |
| `log_lines.py` | the log lines of the last 10 minutes of the pods of a selector, with their times, from the API and from crictl (`k8s.log_lines()`, `node.cri.log_lines()`) |
| `pod_detail.py` | the owner, the node selector and the tolerations of each pod, the containers that fail (`Pod.containers`), and the node selector of each Deployment |
| `apt_history.py` | the apt runs of the last 30 days on each node, and the last change of one package (`node.dpkg.history()`) |
| `packages.py` | the Kubernetes packages on each node against the newest in the repository |
| `write_client.py` | a client for a system: a plain class whose methods take the node |
| `limits.py` | a client with `Limits`: the questions work, and each refused call raises `Refused` (also an Ansible play) |
| `reboot_methods.py` | the start of a reboot (`via=`), and a start that fails (no reboot) |
| `image_file.py` | a file from a container image (no platform) |
| `deb_file.py` | a file from a Debian package in an apt repository (no platform) |
| `ci_builds.py` | the newest builds of a Concourse job, with their status and time (`Concourse.builds()`, no platform) |
| `concourse_log.py` | the log of a Concourse build or of one of its reruns (no platform) |

These demos make a change and remove it again:

| Demo | Shows |
|---|---|
| `tour_node.py` | files, sysctls, units, the API object of a node, a command on all nodes, and a file that the demo makes and removes under sudo |
| `k8s_objects.py` | a namespace, labels, annotations and scale, with `handle.undo()` |
| `sriov_vfs.py` | the VFs of a PF that the demo makes (`create_vfs()`), the settings of one VF (`set_vf()`), and `handle.undo()` (the PF must have no VFs: `KTEST_PF`) |
| `netns_changes.py` | a VLAN interface on a dummy interface, its state, an address and a route, each undone with `handle.undo()` |
| `netns_links.py` | a dummy link that the demo moves into the namespace of a process (`node.netns_of(pid)`), with a new name, an MTU and a rename, each undone with `handle.undo()`, then `delete_link()` |
| `nic_settings.py` | an offload feature, the rings and the queues of one interface, each undone with `handle.undo()` (`KTEST_IFNAME`: an interface that carries no traffic) |
| `kernel_modules.py` | a kernel module that the demo loads and unloads with `handle.undo()`, a second load that changes nothing, and the error of a missing module |
| `set_sysctl.py` | a sysctl that the demo changes and sets back with `handle.undo()`, and the errors of a missing sysctl and a refused value |
| `pod_latency.py` | a netem delay in the network namespace of a pod |
| `network_check.py` | network checks from a temporary pod: reachability, the MTU, loss and latency |
| `deploy_and_probe.py` | two pods and a probe, with a cleanup in the `try/finally` of the demo and `handle.undo()`; the labels of the demo |

These demos make a change that stays, or reboot a node:

| Demo | Shows |
|---|---|
| `restart_unit.py` | a restart of the kubelet (`node.systemd.restart()`), then a wait until the node is Ready, and the error of a missing unit |
| `label_nodes.py` | a change that stays: ktest-api does not undo it (`DRY_RUN` is `True` by default) |
| `reboot.py` | one reboot, step by step |
| `reboot_timeline.py` | a reboot and the recovery times |
| `rolling_reboot.py` | a reboot policy in the demo: it reboots a node only if the other nodes are Ready |
