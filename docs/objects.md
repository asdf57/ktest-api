# The objects

Back to the [README](../README.md).

A part that a node has is an attribute of the node, with its own methods:

- `node.netns`: the host network namespace;
- `node.cri`: the container runtime;
- `node.journal`: the systemd journal;
- `node.systemd`: systemd on the node;
- `node.dpkg`: the installed packages and the apt history;
- `node.inventory`: the entry of the node in the Ansible inventory.

A `Node` is the machine over SSH.
Its view in Kubernetes is `api.k8s.node(node)`.

## Typed classes and raw data

Each object that ktest-api understands is a typed class (`Pod`, `Sandbox`, `Container`,
`Interface`, `Unit`, `Process`, ...).
Use its fields first.

Raw data is a plain `dict`.
Examples: the `.raw` field of a class, `k8s.get()` and `k8s.list()`, `result.json()`,
`node.inventory.hostvars` and `nodes.group_vars()`.

Read raw data with `.get()`, not with `[]` chains.
Then check the result.
`k8s.pods("n", raw=True)[0].raw.get("spec", {}).get("nodeName")` gives `None` if a level is missing.

### The raw flag

Each class that ktest-api builds from the output of a command or an API has `.raw`.

`.raw` is `None` by default.
With `raw=True`, `.raw` holds the data that the source sent.

- Each method that returns such a class has the parameter `raw: bool = False`.
- The flag also applies to the objects inside the result: the entries of a `Journal`, the units of a
  `BootTimeline`, the filters of a `TcState`.
- With raw=True, `.raw` is the source as it came: the JSON object, or the fields of the text line.
- A field that the class does not have yet is in `.raw`. Ask for it with raw=True.
- `.raw` is not part of `==`, `hash()` or `repr()`.
- A class that is a part of another class has no `.raw` of its own: the `.raw` of the parent holds its
  source. Examples: `Vxlan` (in `Interface.raw`), `NextHop` (in `Route.raw`), `NftRule` (in
  `NftRuleset.raw`), `AptChange` (in `AptEvent.raw`).
- `Device.raw` holds the link targets of find and the text of numa_node. `VfCount.raw` holds the text of
  sriov_numvfs and sriov_totalvfs. `MlxParam.raw` holds its row of `mstconfig query`.

`unit_timeline()`, `boot_timeline()` and `journal.entries()` also read more with raw=True.
Without it, systemctl and journalctl send only the properties and fields that the class reads.
With raw=True, they send all of them (more data).

## The node

`api.nodes` and `api.node(name)` give the nodes.

### All the nodes

`api.nodes` is a `Nodes`.

- `nodes.get(name)` gives one node, or `None`.
- `nodes.group(name)` gives the nodes of an inventory group as a `NodeGroup`, sorted by name. It gives
  `None` if the inventory has no group with that name.
  As in Ansible, each host is in the group "all": `nodes.group("all")` gives each node.
- `nodes.others(node)` gives all the nodes except one, as a `NodeGroup`. It gives `None` if no node has
  the name.
- `nodes.run(fn)` and `group.run(fn)` call `fn(node)` for each node at the same time.
  Each node has its own thread.
  The call returns the results of `fn` in a list, in the order of the nodes.
- `nodes.inventory_data()` gives each inventory host as an `InventoryEntry`, by its inventory name.

```python
api.nodes.run(lambda n: n.run("uname -r").stdout.strip())   # ["6.12.0", "6.12.0", ...]
others = api.nodes.others(node)                              # the other nodes; None if no such node
if others is not None:
    others.run(lambda n: n.reachable())
```

### The methods of a node

- `node.run(cmd, sudo=..., cwd=...)`: a command. See [Commands on a node](commands.md).
- `node.reboot(via=...)`: a reboot. See [Reboots](reboots.md).
- `node.file(path, max_bytes=None)`: a `FileContent` (`.path`, `.text`, `.truncated`), or `None`.
  With `max_bytes`, the text has at most that many bytes, and `.truncated` tells if the file is longer.
  - It reads as the SSH user. `sudo=True` reads under sudo.
  - The [Limits](limits.md) of `Nodes` apply.
- `node.has_file(path)`: `True` if the path exists.
- `node.real_path(path)`: the path after the symlinks, or `None`.
- `node.replace_file(path, content)` and `node.restore_file(path)`: see [Changes and undo](changes.md).
- `node.processes(comm)`: the processes, with the state and the command line.
- `node.mounts()`: each line of `/proc/self/mountinfo` as a `Mount`. It reads as the SSH user.
  - The fields: `mount_id`, `parent_id`, `major_minor`, `root`, `mount_point`, `options`, `fstype`, `source` and
    `super_options`.
  - `root` is the path in the filesystem that is the root of the mount. A bind mount of a file has the path of
    the file.
  - The paths and the source have the octal escapes of the kernel decoded: `\040` is a space.
  - The mounts are of the mount namespace of the SSH session: the host.
  - The caller filters the list, for example `[m for m in node.mounts() if m.mount_point == "/opt/cni/bin/portmap"]`.
  - A line of a wrong form, and an empty file, raise `JSONError`.
- `node.cni_configs()`: the CNI configuration files of `/etc/cni/net.d` as `CniConfig` objects.
  - The files have the extension `.conf`, `.conflist` or `.json`, as libcni reads them. The list is in the order of
    the names: the container runtime uses the first file.
  - The fields: `path`, `name`, `cni_version`, `plugins` (the type of each plugin, in order) and `raw` (the JSON
    object, with `raw=True`).
  - It runs under sudo by default: containerd and kind make the directory with the mode 0700.
  - `None`: the directory does not exist. `[]`: it has no such file.
  - It reads each file with `node.file()`. Thus `allowed_file_paths` applies to each file.
  - A file that is not a JSON object, a `.conflist` with no list of plugins, and a plugin with no type raise
    `JSONError`.
- `node.filesystems()`: the size, the use and the inodes, as `df`.
  A mount that `df` cannot read (for example "Operation not permitted") is not in the list.
- `node.certificate(path)`: the subject, the issuer and the end date, or `None`. openssl runs as the SSH user;
  give `sudo=True` for a file that only root can read.
- `node.boot_id()` and `node.reachable()`.
- `node.devices()`: the devices behind the interfaces. See [Network interfaces and devices](network.md).
- `node.mlnx_ofed_version()`: the Mellanox OFED version. A missing `ofed_info` raises `CommandFailed`.
- `node.facts()`: the host, the OS, the kernel, the CPUs, the memory, the boot and the clock (see below).
- `node.conntrack()`, `node.kernel_modules()`, `node.sysctl(names)`, `node.set_sysctl(name, value)`,
  `node.load_module(name)`, `node.unload_module(name)`: see [The kernel](#the-kernel).

`node.kernel_cmdline()` gives the parameters of the kernel command line (`/proc/cmdline`) as a
`KernelCmdline`:

- `params` has the last value of each parameter.
- `params_all` has each value, in the order of the line.
- A flag (a parameter with no `=`) has the value `None`.
- `get(name)` gives the value.
- `has(name)` tells if the parameter is on the line.
- The quotes are read as the kernel reads them: `a="b c"` gives `b c`.

`node.facts()` gives the basic facts of the node as a `Facts`:

- `hostname`, `kernel` and `architecture` (`uname -n -r -m`);
- `os_name` and `os_version` (`NAME` and `VERSION_ID` of `/etc/os-release`, or of `/usr/lib/os-release`
  if `/etc/os-release` does not exist);
- `cpus` and `cpu_model` (`lscpu -J`);
- `memory_bytes` (`MemTotal`), `uptime` (seconds) and `boot_time` (Unix time);
- `ntp_synchronized` (`timedatectl show`);
- `clock_offset`: the offset of the clock in seconds (`timedatectl timesync-status`).
  It is `None` if systemd-timesyncd does not run, or has no offset yet.
  It is also `None` if `timesync-status` does not end in 5 seconds.
  The node stops it with `timeout`: D-Bus can wait 25 seconds for a start of timesyncd.

The commands run as the SSH user.

`node.cgroup_version()` gives 2 for the unified hierarchy, and 1 for the legacy or hybrid hierarchy.

- It reads the filesystem type of `/sys/fs/cgroup`: `cgroup2fs` is 2, `tmpfs` is 1.
- It does not read the kernel command line.
  A parameter on the command line is only a request.
  The mount shows the version that the node uses.

## The kernel

These questions read files of `/proc` as the SSH user (`ktest_api.kernel`).
A normal user can read these files. Some sysctls are the exception.

- `node.conntrack()` gives the connection tracking table as a `Conntrack`, or `None` if the module
  `nf_conntrack` is not loaded.
  - `count` and `max`: `nf_conntrack_count` and `nf_conntrack_max`.
  - `found`, `invalid`, `insert_failed`, `drop`, `early_drop`, `search_restart`: the counters of
    `/proc/net/stat/nf_conntrack`, summed over the CPUs.
  - A counter is `None` if the kernel does not count it.
  - It needs no `conntrack` tool.
- `node.kernel_modules()` gives each loaded module as a `KernelModule`: `name`, `size`, `used_by`, `state`.
- `node.sysctl(names)` gives a dict: the value of each name, or `None` if the kernel has no such sysctl.
  - A name is `net.ipv4.ip_forward`, or `net/ipv4/conf/eth0.100/rp_filter` for an interface name with a dot.
  - A file that only root can read (`net.ipv4.tcp_fastopen_key`) raises `CommandFailed`.
  - A group of sysctls (`net.ipv4`) raises `CommandFailed`: it is a directory.
- `node.set_sysctl(name, value)` writes one sysctl and returns a `Handle`. See [Changes and undo](changes.md).
  - It reads the old value with `node.sysctl()` first. `handle.undo()` writes the old value back.
  - It writes the file under `/proc/sys` with `tee` under sudo, as `sysctl -w` does.
    `sysctl -w` exits with 255 for each failure, and 255 is also the failure of ssh.
  - A sysctl that the kernel does not have raises `NotFound`. Nothing changes.
  - A value that the kernel refuses raises `CommandFailed` ("Invalid argument").
- `node.load_module(name)` and `node.unload_module(name)` load or unload one kernel module and return a `Handle`.
  - They run `modprobe -- <name>` and `modprobe -r -- <name>` under sudo, with no module options.
  - They read the old state with `node.kernel_modules()` first. `/proc/modules` writes `_` for `-`.
  - A module that is in the asked state already does not change. Its `handle.undo()` does nothing.
  - `undo()` of `load_module()` runs `modprobe -r`. modprobe also unloads the modules that the module needs and
    that no other module uses.
  - A module that the node does not have raises `NotFound` ("Module x not found").
  - A module that is in use or built into the kernel cannot unload: `CommandFailed`.

## The journal and systemd

- `node.journal.entries()`: the journal entries, with filters.
  `tail=n` makes journalctl send only the newest `n` entries that match (`-n`).
  Thus less data comes over SSH.
  `tail` does not make a search quicker: if no entry matches `match=`, journalctl reads the whole boot.
  On a big journal, this can take a minute (60 s on one lab node).
  Give `since=` on a busy node, for example `entries(match="oom", since="-10m", tail=20)`.
  `len(journal.entries)` is the count of the matches; `groups` counts them by the first capture group.
  A `Journal` has no `truncated`: `tail` selects the newest entries (see [A cut result](limits.md#a-cut-result)).
  It gives `None` if the boot is not in the journal (journalctl says "No journal boot entry found" or
  "No such boot"). It gives an empty `Journal` if the boot is in the journal and no entry matches.
- `node.journal.boots()`: the boots in the journal, for `entries(boot=...)`.
- `node.journal.kernel_problems(boot)`: a short form of `entries()` for common kernel problems
  (hung tasks, OOM kills, Oops). It takes `tail` as `entries()` does, and gives `None` for a boot that is not
  in the journal.
  `ktest_api.KERNEL_PROBLEMS` is its regular expression.
- `node.systemd.unit(name)`: the state of one unit now, as a `Unit`, or `None` if systemd has no such unit.
  - The fields: `name`, `load_state`, `active_state`, `sub_state`, `result`, `restarts`, `main_pid`,
    `exec_main_code` and `exec_main_status` (the exit of the last main process), `fragment_path` (the unit file).
  - The times of the last start and stop are seconds since the boot: `activating`, `active`, `main_started`,
    `deactivating`, `inactive`.
  - `systemctl show` sends only a fixed list of properties, also with raw=True.
    `Environment` is never among them, because it can hold a secret.
  - It reads as the SSH user.
- `node.systemd.restart(name)`: an action. It runs `systemctl restart -- <name>` under sudo, and returns `None`.
  - systemctl waits for the restart job: the stop and the start of the unit.
  - `restart()` does not wait for more. A caller waits with `wait.node_ready()`, `wait.until()` or `unit()`.
  - A unit that systemd does not have raises `NotFound`. A unit that does not start again raises `CommandFailed`.
- `node.systemd.boot_timeline()`: the milestones of a boot.
- `node.systemd.unit_timeline()`: each unit that started in this boot, in order, as
  `systemd-analyze plot`.

## The inventory

- `api.ansible.inventory()` gives each host as an `InventoryEntry` (`name`, `groups`, `hostvars`).
- `node.inventory.groups` and `node.inventory.hostvars` give the groups and the merged vars of one
  node, as a play sees them.
  As Ansible's `group_names`, `groups` does not contain "all".
- `api.nodes.group(name)` gives the nodes of a group.
- `api.nodes.group_vars(name)` gives the vars of the group itself, as `group_vars/<name>.yml` and the
  inventory set them.
  `group_vars("all")` gives the vars of the group "all", or `{}` if the inventory sets none.
  ktest-api does not render the values: `{{ ... }}` stays as text.
- `api.ansible.group_vars()` gives the vars of each group, as `{group: {var: value}}`.
- `api.ansible.play(...)` runs an Ansible play.
  `ktest_api.Ansible(inventory)` gives the same without a cluster.

## The packages

The packages that dpkg installed on a node: `node.dpkg.packages()`, `node.dpkg.package(name)`,
`node.dpkg.package_of(path)`, `node.dpkg.files(name)`.
The apt runs of the apt history: `node.dpkg.history(since, package)` gives `AptEvent` objects, newest first.
See [Installed packages on a node](packages.md).

## The container runtime

`node.cri` reaches the container runtime through crictl (`ktest_api.cri`).

- It works with each crictl version from v1.11 to v1.37.
- It also works when the API server is down.
- `version().crictl` is "unknown" for a dev build of crictl, as `crictl --version` prints it.

Questions: `version()`, `sandboxes()`, `sandbox(pod)`, `containers(pod=...)`, `status(c)`,
`inspect(c)`, `logs(c, tail=..., max_bytes=...)`, `log_lines(c, since=..., tail=..., max_bytes=...)`, `images()`,
`stats()`.

- `logs()` gives a `LogText`, as `k8s.logs()` does.
  With `max_bytes`, crictl sends at most that many bytes.
  These bytes include the time of each line.
  `.truncated` is `True` if the log is longer.
- `log_lines()` gives the lines as `Items[LogLine]`, as `k8s.log_lines()` does.
  The lines of the stdout and the stderr are in the order of their times.

- `status()` gives the exit code, the reason and the times.
- `inspect()` gives an `Inspect`: the ID, the state and the pid. With raw=True, `.raw` has the
  "info" of the runtime.

Actions: `stop(c)`, `remove(c)`, `stop_sandbox(s)`, `remove_sandbox(s)`, `exec(c, argv)`,
`pull(image)`.

## Kubernetes

`api.k8s` has these calls:

| Kind | Calls |
|---|---|
| Questions | `version`, `get`, `list`, `pod`, `pods`, `running_pods`, `logs`, `log_lines`, `node`, `nodes` |
| Typed questions | `usage`, `kubelet_config`, `health`, `service_endpoints`, `workload`, `workloads`, `events` |
| Actions | `apply`, `create_namespace`, `set_labels`, `set_annotations`, `patch`, `delete`, `scale`, `rollout_restart`, `cordon`, `uncordon` |

### Nodes of the API

`api.k8s.node(node)` and `api.k8s.nodes()` give the Node object of the API as a typed `K8sNode`.

- `node()` returns `None` if the node is not in the cluster.
- A `K8sNode` has the fields below.
  With `raw=True`, `.raw` has the whole object, as `kubectl get node -o yaml`.
- Its fields: `name`, `labels`, `annotations`, `unschedulable`, `taints`, `pod_cidrs`, `ready`,
  `conditions`, `internal_ip`, `addresses`, `capacity` and `allocatable`
  (`{"pods": "110", ...}`), `boot_id`, `kubelet_version`, `kernel_version`, `os_image`,
  `container_runtime`, and `raw`.
- `taints` has a `Taint` for each taint: `key`, `value` and `effect`.
- `conditions` has a `NodeCondition` for each type (`"Ready"`, `"MemoryPressure"`, ...).
  A `NodeCondition` has `status` (`"True"`, `"False"` or `"Unknown"`), `reason` and `last_transition_time`.
- `to_json()` gives the fields without `raw` as a dict. A wait shows it as its last state.
- It has only the fields that each Kubernetes version since 1.23 has.
- A field that the kubelet did not report yet is empty.

`api.k8s.cordon(node)` and `uncordon(node)` return a `Handle`.

### Resource use

`api.k8s.usage(node)` gives the resource use of a node and of its pods as a `NodeUsage`.

- The kubelet measures the values. The method reads the stats summary of the kubelet through the API server.
- The request is fixed: `GET /api/v1/nodes/<node>/proxy/stats/summary`. The caller gives only the node.
- It needs no metrics-server. It works with each Kubernetes version since 1.23.
- `read_only` allows this one proxy request. `kinds` must have the kind `Node`.
- It returns `None` if the node is not in the API.
- A `NodeUsage` has `node`, `cpu_cores`, `memory_bytes` (the working set, as `kubectl top`), `fs_used_bytes`,
  `fs_capacity_bytes`, `interfaces` and `pods`.
- Each `InterfaceUsage` has `name`, `rx_bytes` and `tx_bytes`.
- Each `PodUsage` has `namespace`, `name`, `cpu_cores`, `memory_bytes` and `containers` (`ContainerUsage`).
- A value is `None` when the kubelet has no value yet.

### Health of the API server

`api.k8s.health()` gives the health of the API server as a `Health`.

- The requests are fixed: `GET /readyz?verbose` and `GET /livez?verbose`.
- `ready` is `True` if readyz answers 200. `live` is `True` if livez answers 200.
- A failed check is an answer, not an error: the endpoint answers 500, and `ready` or `live` is `False`.
- `checks` has each `HealthCheck`: `endpoint`, `name`, `ok` and `reason`.
  The API server sends `reason withheld` for most failed checks. Its log has the cause.
- It works with each Kubernetes version since 1.23. `read_only` allows the requests.

### Kubelet configuration

`api.k8s.kubelet_config(node)` gives the configuration that the kubelet of a node uses now, as a `KubeletConfig`.

- The request is fixed: `GET /api/v1/nodes/<node>/proxy/configz`. The caller gives only the node.
- It works with each Kubernetes version since 1.23.
- `read_only` allows this one proxy request. `kinds` must have the kind `Node`.
- It returns `None` if the node is not in the API.
- A `KubeletConfig` has the fields that a diagnosis reads first:
  `cgroup_driver`, `cgroup_root`, `max_pods`, `pod_pids_limit`, `eviction_hard`, `eviction_soft`,
  `kube_reserved`, `system_reserved`, `enforce_node_allocatable`, `container_log_max_size`,
  `container_log_max_files`, `serialize_image_pulls`, `max_parallel_image_pulls`, `cluster_dns`,
  `cluster_domain`, `feature_gates`, `fail_swap_on`, the manager policies, `resolv_conf`, `static_pod_path`,
  `container_runtime_endpoint`, the image GC thresholds, the shutdown grace periods,
  `runtime_request_timeout`, `node_status_update_frequency`, `kube_api_qps` and `kube_api_burst`.
- A field that the kubelet does not send has its empty value.
  For example, Kubernetes 1.23 has no `containerRuntimeEndpoint` in the configuration.
- `.raw` (with `raw=True`) has all the fields of the kubelet.

### Services and endpoints

`api.k8s.service_endpoints(namespace, name)` gives a Service and its endpoints as a `ServiceEndpoints`.

- It reads the Service, then the EndpointSlices with the label `kubernetes.io/service-name=<name>`.
- The slices are of `discovery.k8s.io/v1`. Kubernetes has it since 1.21.
- `kinds` must have the kinds `Service` and `EndpointSlice`.
- It returns `None` if the Service does not exist.
- A `ServiceEndpoints` has `namespace`, `name`, `type`, `cluster_ip`, `ports` (`ServicePort`), `selector` and
  `endpoints`.
- Each `Endpoint` is one address: `ip`, `ready`, `serving`, `terminating`, `node`, `pod` and `ports`
  (`EndpointPort`).
- The conditions follow the API: a missing `ready` or `serving` is `True`, a missing `terminating` is `False`.

### Pods of the API

`api.k8s.pods(node=node)` gives the pods on a node.

`api.k8s.pod(namespace, name)` gives one pod as a `Pod`.

- It returns `None` if the pod or its namespace does not exist.
- With `raw=True`, `.raw` has the API object.
- `api.k8s.get("v1", "Pod", name, namespace)` stays: it gives the object as a dict.

See [Pods](#pods) for the fields.

### Logs

`api.k8s.logs(namespace, pod, container=None, tail=None, previous=False, max_bytes=None)` gives the
log of a container from the API, as a `LogText`.

- `.text` is the log.
- `previous=True` gives the log before a restart.
- With `max_bytes`, the text has at most that many bytes.
- `.truncated` is `True` if the log is longer than `max_bytes`.

`api.k8s.log_lines(namespace, pod, container=None, previous=False, since=None, tail=None, max_bytes=None)` gives
the lines of the log as `Items[LogLine]`.

- Each `LogLine` has `time` (a UTC datetime, to the microsecond) and `text` (without the time and the newline).
- The API gets `timestamps=true`. The answer is buffered: all lines come at once.
- `since` is a datetime. A datetime without a time zone is the local time of this machine, as for the journal.
- The API takes `since` to the second (rounded down). Thus the first lines can be up to 1 second older.
- `tail` gives the last lines after `since`.
- With `max_bytes`, the API sends at most that many bytes, with the time of each line.
  The line that the limit cuts is left out. `.truncated` is `True` if the log is longer.
- `None` and the exceptions are as for `logs()`.
- `logs()` stays: it gives the text without the times.

### Lists

`api.k8s.list(api_version, kind, ..., limit=None)`: with `limit`, the API sends at most `limit`
objects (the first page of the list).

Each Kubernetes list returns `Items`: a list with the field `truncated`.
`truncated` is `True` if the limit cut the list (see [A cut result](limits.md#a-cut-result)).

### Workloads and events

- `workload(kind, name, ns)` and `workloads(kind, ns, label_selector)` give a `Workload` (a Deployment,
  StatefulSet or DaemonSet): `desired`, `ready`, `updated`, `available` and `rolled_out`.
  `node_selector` is the node selector of its pod template (`{}` if none).
- `events(ns, object_name, warnings_only)` gives the `Event`s, oldest first.

## Pods

A `Pod` comes from `api.k8s.pod(...)`, `pods(...)` or `running_pods(...)`.

Its fields:

- `name`, `namespace`, `uid`, `node`, `phase`, `state`, `ready`, `restarts` and `deleting`;
- `ips`: the IP addresses from `status.podIPs`, IPv4 and IPv6;
- `runtime_uid`: the UID that the container runtime knows. For a static pod, it is the UID of the mirror pod.
- `raw`: the API object with `raw=True`, else `None`.

Two properties:

- `label`: the text `namespace/name`.
- `running`: `True` if the phase is `Running`, each container is ready, and the pod is not being deleted.

### Where the pod can run

- `owner`: the controller owner as `"Kind/name"`, for example `"ReplicaSet/work-01-6b6d5546c5"`.
  It is `None` if the pod has no owner with `controller: true`.
- `node_selector`: `spec.nodeSelector`, for example `{"kubernetes.io/hostname": "beelink"}`. It is `{}` if none.
- `tolerations`: a `Toleration` for each item of `spec.tolerations`. It is `[]` if none.
  A `Toleration` has `key`, `operator` (`"Equal"` if the API has none), `value`, `effect` and `seconds`.
- `unschedulable`: the message of the condition `PodScheduled` if its status is `False`, else `None`.

### The other fields of the status

- `start_time`: `status.startTime` (RFC 3339), or `""` before the kubelet takes the pod.
- `qos_class`: `"Guaranteed"`, `"Burstable"` or `"BestEffort"`.
- `priority_class`: `spec.priorityClassName`, or `""`.

### Containers

`containers` has a `PodContainer` for each container: the init containers first, then the others.
A `PodContainer` joins the spec and the status of the container by its name:

- `name`, `init` (`True` for an init container), `image` (from the spec), `ready` and `restarts`.
- `state`: `"running"`, `"waiting"` or `"terminated"`. It is `""` if the container has no status yet.
- `reason`: the reason of the state, for example `"CrashLoopBackOff"` or `"ImagePullBackOff"`, or `""`.
- `exit_code`: the exit code of a terminated state, else `None`.
- `last_reason`, `last_exit_code` and `last_finished_at`: the last terminated state, for example `"OOMKilled"`.
- `cpu_request`, `cpu_limit`, `memory_request` and `memory_limit`: the text of the API (`"100m"`, `"50Mi"`).
  A value is `None` if the spec has none.

### The network of a pod

A `Pod` is data: it has no link to the nodes.

- `api.pod_netns(pod)` is the network namespace of the pod.
- `api.pod_netns(pod).interfaces()` and `.address_of()` read the addresses in the pod.

## Waits

`api.wait` has `node_ready`, `pods_settled`, `pods_ready`, `new_boot` and `until`.

- A long wait writes a "still waiting" line each 60 seconds.
- `until(..., status=fn)` adds the return value of `fn()` to the line.
- `until(..., report_every="5s")` writes the line more often.

### The result of a wait

`node_ready`, `pods_settled` and `pods_ready` return a `WaitResult`:

- `ok`: `True` if the wait reached its condition. A `WaitResult` is true if `ok` is true.
- `elapsed`: the seconds of the wait.
- `state`: the last state that the wait saw.

With `check=True` (the default), a wait that runs out of time raises `WaitTimeout`.
Its `.result` is the `WaitResult`.
With `check=False`, the wait returns the `WaitResult` with `ok` `False`.

`new_boot()` returns `True` when the boot ID changes, or `False` if `stopping` is set first.

`until(fn)` returns the first true value of `fn()`.
It returns `None` if `stopping` is set first, or if the time runs out with `check=False`.

### Wait until pods are ready

`api.wait.pods_ready(namespace, label_selector, node, name, min_count=0, timeout="10m", interval="5s",
check=True)` waits until the pods are ready.

- The filters are those of `api.k8s.pods()`. `namespace=None` selects all namespaces.
- Each `interval`, the wait reads a new list of the pods.
- The wait ends when at least `min_count` pods match and each pod that matches is ready.
  A pod is ready when each of its containers is ready (`Pod.ready`).
- With `min_count=0`, no match is a success.
- An API error does not stop the wait. It goes into the state as `{"error": ...}`.
- The state has `counts` (the pods in each state), `summary`, `ready`, `not_ready` and `pods` (the count).
- `not_ready` has at most 20 pods: `namespace`, `name`, `state`, and `not_ready` (the containers that are not ready).
- The "still waiting" line shows the summary, for example `1 of 2 ready (min_count 2) Running=2`.
- `min_count` less than 0 raises `InvalidValue`.
- `api.k8s.pods()` and `api.wait.until()` stay: use them for another condition.

## Network namespaces

`ktest_api.net` has the network namespaces and the probes.

- `node.netns` is the host network namespace of a node.
- `api.pod_netns(pod)` is the namespace of a pod.
- `node.netns_of(pid)` is the namespace of a process on the node, for example the main process of a container.
  Its label is `<node>/pid:<pid>`. Nothing runs when you make it.
  Each call enters the namespace with `nsenter` under sudo, and raises `NotFound` if the process does not exist.
- `netns.iptables(table)` gives the rules by chain.
- `device.devlink_info()` and `device.devlink_params()` give a `DevlinkInfo` and `DevlinkParam`s.
  See [Network interfaces and devices](network.md).

### Probes

A probe sends pings from one namespace to a target.
It is a measurement: a probe with no replies is a result, not an exception.

```python
res = node.netns.probe(api.pod_netns(pod)).count(5).run()
res.expect_reachable().ok
res.expect_path(out="eth0", arrives_on="eth0").evidence
```

- `a.probe(b)` builds a probe from `a`. The target `b` is a `NetNS`, a target of `at()`, or an IP address.
- `b.at("eth0.100")` selects one interface of `b` as the target.
- `.via(ifname)` sends through one interface of the source (`ping -I`).
- `.count(n)` sets the number of pings. The default is 3.
- `.run()` sends the probe: `ip route get`, then ping. ip, ping and tcpdump run under sudo.
  Nothing goes out before `run()`.

When the target is a namespace, tcpdump in the target sees the interface where the pings arrive.
Each version of tcpdump works.

`run()` gives a `ProbeResult`:

- `sent` and `received`: the count of pings and of replies;
- `rtt_avg` and `rtt_max`: the round trip times in ms, or `None`;
- `out_interface` and `source_address`: the route at the source;
- `arrivals`: an `Arrival` (`interface`, `source_address`) for each ping that tcpdump saw in the target;
- `output`: the output of ping;
- `errors`: the failures of ip or tcpdump.

If a part of the probe cannot see its data (for example, tcpdump is not installed),
`errors` and the evidence of `expect_path()` tell the cause.

The expectations of a `ProbeResult`:

- `expect_reachable()`: at least one reply came back.
- `expect_unreachable()`: no reply came back.
- `expect_loss(below)`: less than `below` percent of the pings were lost.
- `expect_latency(max_below_ms)`: each reply came back in less than `max_below_ms` ms.
- `expect_path(out, source, arrives_on)`: the route at the source, and the interface in the target.
- `expect_mtu(mtu)`: the path carries packets of exactly `mtu` bytes with Don't Fragment, and nothing larger.
  It sends two more pings.

### DNS

`netns.dns(name, type="A", server=None)` sends one DNS query from the namespace and gives a `DnsAnswer`.

- The node needs dig: the Debian package `bind9-dnsutils`.
  Without dig, the call raises `CommandFailed` with "dig is not installed on <node>: install bind9-dnsutils".
- It runs one exact command: `dig +yaml +time=2 +tries=2 -t <type> @<server> <name>`.
  In a pod, nsenter runs it under sudo.
- `type` is `A`, `AAAA`, `SRV` or `PTR`. For `PTR`, give the name in `in-addr.arpa` or `ip6.arpa`.
- `server=None` in a pod: the first DNS server that kubelet gives the pod (`crictl inspectp`,
  `info.config.dns_config.servers`).
  In the host namespace, dig uses `/etc/resolv.conf` of the node.
- A `DnsAnswer` has `name`, `type`, `server`, `rcode`, `answers` and `time_ms`.
- `rcode` is the status of the reply, for example `NOERROR` or `NXDOMAIN`.
  It is `timeout` if no server replies. A timeout is an answer, not an exception.
- `answers` has the data of each answer record of the type, for example `10.96.0.1`.
  A CNAME record is not in `answers`.

### nftables

`netns.nftables()` gives the nftables ruleset as an `NftRuleset`.

- It runs `nft -j list ruleset` under sudo.
- `tables` has each `NftTable`: `family`, `name` and `handle`.
- `chains` has each `NftChain`: `family`, `table`, `name`, `handle`, `type`, `hook`, `priority`, `policy`
  and `rule_count`.
  A regular chain has no type, hook, priority and policy: `""` and `None`.
- `rules` has each `NftRule`: `family`, `table`, `chain`, `handle`, `expr`, `packets`, `bytes` and `comment`.
- `expr` is a short text of the expressions, for example `ip daddr 172.22.0.1 counter jump DOCKER_OUTPUT`.
  It is not the exact syntax of nft.
- `packets` and `bytes` come from the counter of the rule. A rule with no counter has `None`.
- A rule of iptables-nft has `xt` expressions. nft shows only their names, for example `xt match comment`.
- A namespace with no nftables rules gives empty lists.

### tc

`netns.tc(ifname)` gives a `TcState`, or `None` if the device does not exist.

- A `TcState` has the `Qdisc`s and the `TcFilter`s of a device, with their `TcAction`s and counters.
- `expect_qdisc()`, `expect_filter()` and `packets()` read it.

## Clients for other systems

`ktest_api.registry` gives files from container images.
`ktest_api.deb` gives files from Debian packages.
Both need no platform.

`ktest_api.osb` and `ktest_api.concourse` are clients for other systems.
See [Clients for other systems](clients.md).

## Expectations

An `expect_*` method returns an `Expectation`: a name, a result (`ok`), the node and the evidence.
It records nothing.
The program decides what to do with it.
