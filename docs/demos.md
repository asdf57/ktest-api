# Demos

Back to the [README](../README.md).

`demos/` has short programs. Each demo is a complete example in one file. It makes its own
`Platform` in its code. It reports with a logger (`logging`), not with `print`. The log lines of
ktest-api (the logger "ktest_api") show in the same output. A demo has no command-line options.
Run a demo from the root of the checkout, for example `uv run python demos/tour_node.py`.

`Platform()` gets the inventory, the SSH key and the kubeconfig from the environment. The other
settings are constants at the top of each demo. Their defaults are for the reboot lab. Set these
environment variables:

- `KTEST_INVENTORY`: the Ansible inventory. `Platform` reads it.
- `KTEST_SSH_KEY`: the SSH key. `Platform` reads it. Without it, SSH uses the agent.
- `KTEST_KUBECONFIG`: the kubeconfig. `Platform` reads it.
- `KTEST_NODE`: the node that the demo uses.
- `KTEST_REBOOT_COMMAND`: a reboot command on this machine (only `reboot.py` and
  `reboot_timeline.py`). If it is not set, the demo uses the operator script of the lab. If that
  script does not exist, the demo uses `systemctl reboot` over SSH.
- `CONCOURSE_URL`, `CONCOURSE_USER`, `CONCOURSE_PASSWORD`, `CONCOURSE_TEAM`, `CONCOURSE_PIPELINE`,
  `CONCOURSE_JOB`, `CONCOURSE_BUILD`, `CONCOURSE_ATTEMPT`: the build for `concourse_log.py`.

| Demo | Shows |
|---|---|
| `tour_node.py` | files, sysctls, units, the API object of a node, a command on all nodes, sudo |
| `tour_network.py`, `tour_containers.py` | the network state and the containers of a node (`node.cri`, read-only) |
| `journal.py` | journal entries with filters |
| `node_report.py`, `boot_story.py` | a node report; the milestones of a boot |
| `pod_latency.py`, `network_check.py` | a change in a pod network namespace; network checks |
| `reboot.py` | one reboot, step by step |
| `reboot_methods.py` | the start of a reboot (`via=`), and a start that fails |
| `reboot_timeline.py` | a reboot and the recovery times |
| `unit_timeline.py` | every unit that started in this boot, in the order of its start |
| `write_client.py` | a client for a system: a plain class whose methods take the node |
| `crd_extension.py` | a client for a product on the cluster: Shields (it must be installed) |
| `k8s_objects.py` | a namespace, labels, annotations and scale, with `handle.undo()` |
| `limits.py` | a client with `Limits`: the questions work; an action, a kind outside `kinds` and a file outside `allowed_file_paths` raise `Refused` |
| `image_file.py` | a file from a container image (no platform) |
| `deb_file.py` | a file from a Debian package in an apt repository (no platform) |
| `concourse_log.py` | the log of a Concourse build or of one of its reruns (no platform) |
| `nic.py` | the interfaces and devices of a node: ethtool, SR-IOV, devlink, Mellanox (read-only) |
| `mellanox.py` | each Mellanox device of each node: PCI, SR-IOV, devlink, firmware, mlxconfig, and the count of cards, PFs and VFs (`Nodes`, read-only; mlxconfig takes about 4 s for each card) |
| `kernel_cmdline.py` | the kernel command line, its iommu parameters and the cgroup version of each node (`Nodes`, read-only) |
| `packages.py` | the Kubernetes packages on each node against the newest in the repository (read-only) |
| `node_facts.py` | reads only: SSH, the API and the journal of each node; commands run as the SSH user |
| `deploy_and_probe.py` | a change and its cleanup in the script's own `try/finally`, with `handle.undo()`; the script's own labels |
| `label_nodes.py` | a change that stays: ktest-api does not undo it (`DRY_RUN` is `True` by default) |
| `rolling_reboot.py` | a reboot policy in the script (the other nodes are Ready) |
