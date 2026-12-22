# ktest-api

ktest-api controls the nodes and the cluster of a Kubernetes site from Python.

- It runs commands on the nodes over SSH.
- It applies and reads Kubernetes objects.
- It waits for nodes and pods, and it reboots nodes.

[ktest](https://github.com/asdf57/ktest) is a test platform that uses ktest-api.

ktest-api needs Python 3.12 or later.
`Kubernetes` needs a kubeconfig.
`Nodes` needs an Ansible inventory and SSH access to the nodes.

## A mechanism with no opinions

ktest-api does exactly what the caller asks:

- It sends the manifest and the command of the caller as they are.
- It adds no labels or names.
- It records nothing and undoes nothing by itself.
- A change returns a `Handle` with the old state. `handle.undo()` restores the old state when the
  caller calls it.
- It has no guards and no prompts. A reboot does not ask, and it does not check the other nodes.
- It installs no signal handler. Ctrl-C raises `KeyboardInterrupt`, as in each Python program.

[DESIGN.md](DESIGN.md) gives the rules.

## Install

```sh
uv add "ktest-api @ git+https://github.com/asdf57/ktest-api"
```

## Quick start

Start with one of three classes:

- `Kubernetes` reaches the cluster.
- `Nodes` reaches the hosts over SSH.
- `Platform` reaches both, and links them.

The example asks a question (`api.node()`).
It does actions (`node.run()`, `api.k8s.create_namespace()`).
It undoes a change with its `Handle`.

```python
import ktest_api

k8s = ktest_api.Kubernetes("~/.kube/prod")                        # the cluster only
k8s.pods("kube-system")

with ktest_api.Nodes("hosts.yaml", ssh_key="~/.ssh/id_ed25519") as hosts:  # the hosts only
    worker = hosts.get("worker-1")       # None if the inventory has no host worker-1
    worker.run("uname -r")

with ktest_api.Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519", kubeconfig="~/.kube/lab") as api:
    node = api.node("worker-1")          # None if the inventory has no host worker-1
    print(node.run("uname -r").stdout)
    keepalive = node.set_sysctl("net.ipv4.tcp_keepalive_time", "600")   # a Handle with the old value
    demo = api.k8s.create_namespace("demo")     # a Handle with the old state
    try:
        api.wait.pods_settled(node, timeout="5m")
    finally:
        demo.undo()                      # deletes the namespace, because this call made it
        keepalive.undo()                 # writes the old value back
```

[Kubernetes, Nodes and Platform](docs/platform.md) tells the settings.

## Questions and actions

Each public method is a question or an action.

- A question changes nothing. "Not there" gives `None`, `[]` or `False`. A question never raises
  for "not there".
- An action changes something or waits. If it cannot do its work, it raises a subclass of
  `ktest_api.Error`.
- An action whose object is in the asked state already changes nothing. Its `Handle` does nothing on
  `undo()`. A different state in the way still raises.
- `except ktest_api.Error` catches each failure of ktest-api and nothing else.

[Results, not found and errors](docs/errors.md) gives all the rules and the exceptions.

A result is a typed class (`Pod`, `Interface`, `Unit`, ...).
See [the raw flag](docs/objects.md#the-raw-flag) for `.raw`.
For example: `k8s.pods("n", raw=True)[0].raw`.

## The state of a node and of the cluster

These questions give the state that a diagnosis reads first:

- `api.k8s.usage(node)`: the CPU, the memory, the disk and the network of a node and of its pods.
  The kubelet measures them. No metrics-server is necessary.
- `api.k8s.kubelet_config(node)`: the configuration that the kubelet of a node uses now.
- `api.k8s.health()`: the readyz and livez checks of the API server, and each check that fails.
- `Concourse.builds(pipeline, job)`: the newest builds of a CI job, with their status and times.
- `node.systemd.unit(name)`: the state of one systemd unit: active or not, the result, the restarts and the exit of
  the main process.
- `node.conntrack()`: the connection tracking table: the count, the most entries and the drop counters.
- `node.kernel_modules()`: the loaded kernel modules.
- `node.mounts()`: the mounts of the node, from `/proc/self/mountinfo`.
- `node.cni_configs()`: the CNI configuration files of `/etc/cni/net.d`, in the order that the container runtime reads them.
- `interface.stats()`: the counters of an interface, from the kernel and from the driver (`ethtool -S`).
- `node.netns_of(pid)`: the network namespace of a process, for example a container that is not a pod.
- `api.pod_netns(pod).dns(name)`: one DNS query from a pod, with dig of the node (the package `bind9-dnsutils`).
- `node.netns.nftables()`: the nftables tables, chains and rules, with the counters of the rules.
- `node.sysctl(names)`: the values of sysctls, for example `net.ipv4.ip_forward`.
- `api.k8s.service_endpoints(namespace, name)`: a Service and its endpoints, with their conditions, nodes and pods.
- `api.k8s.log_lines()` and `node.cri.log_lines()`: the lines of a container log, each with its time, from a time on.
- `api.k8s.pods()`: each `Pod` has its owner, its node selector, its tolerations, and why the scheduler cannot place it.
  Its `containers` have the state, the reason (for example `CrashLoopBackOff`), the last exit, the requests and the limits.

[The objects](docs/objects.md) tells the fields.

## Limits

ktest-api has no guards unless the caller turns them on with `ktest_api.Limits`.
By default nothing is limited.
A call has a fixed timeout or its own `timeout=` parameter.
The caller selects the values.
ktest-api enforces them.
A refused call raises `Refused`, and the refused request does not go out.

The rule of `read_only`: no named call of ktest-api changes the site.
It refuses these actions:

- the Kubernetes actions;
- `node.reboot()`, `node.replace_file()`, `node.restore_file()`, `node.set_sysctl()`, `node.load_module()` and
  `node.unload_module()`;
- `node.systemd.restart()`;
- the `Device` actions: `create_vfs()`, `remove_vfs()` and `set_vf()`;
- the `NetNS` actions: `add_vlan()`, `add_address()`, `set_link()`, `add_route()`, `move_link()`, `rename_link()`,
  `delete_link()` and `set_mtu()`;
- the `Interface` actions: `set_feature()`, `set_rings()` and `set_channels()`;
- the `node.cri` actions;
- `Osb.cold_boot()` and `Ansible.play()`.

`read_only` and the path limits do not cover `node.run()` and `netns.run()`.
Only `max_seconds` applies to them.

`allowed_file_paths` limits each path that a caller gives to a node question (`node.file()`, `node.has_file()`,
`node.real_path()`, `node.pull()`, `node.dpkg.package_of()`, `boot_timeline(files=)`), and `node.sysctl()`,
`node.set_sysctl()`, `node.cni_configs()` and `node.conntrack()`.
`allowed_certificate_paths` limits `node.certificate()`.
The two fields are separate: `node.certificate()` gives no file content.

Limits does not make `node.run()` or `netns.run()` safe.
ktest-api cannot judge an arbitrary command.
A consumer that must be safe never gives `node.run()` or `netns.run()` to its users.

Limits has no size cap.
A call that can return much data has its own size parameter.
Each name has one meaning:

- `limit`: the first N items that the source sends (the Kubernetes lists and `Concourse.builds()`).
- `tail`: the last N lines or entries (the logs, the journal).
- `max_bytes`: at most N bytes (the logs, `node.file()`).

`Ansible.play(limit=)` is the one exception: it is the host pattern of Ansible.

`truncated` is `True` when `limit` or `max_bytes` cut the result.
`tail` selects data and never sets it.
A cut list or text gives a wrong answer if nobody sees the cut.
Older data after `tail` is expected.
These results have `truncated`:

- a Kubernetes list and `Concourse.builds()` (`Items`);
- `k8s.logs()` and `node.cri.logs()` (`LogText`);
- `k8s.log_lines()` and `node.cri.log_lines()` (`Items[LogLine]`);
- `node.file()` (`FileContent`);
- `Concourse.build_log_lines()` (`LogLines`).

[Limits](docs/limits.md) tells each field.

## Tools for an agent

[ktest-mcp](https://github.com/asdf57/ktest-mcp) is an MCP server.
It gives an agent read tools on a site.

- It is a consumer of ktest-api, as ktest is.
- It uses only the public API of ktest-api.
- It selects the `Limits` of its profile. ktest-api enforces them.
- It decides which methods an agent can reach. `node.run()` and `netns.run()` are never among them.

## Reference

- [Kubernetes, Nodes and Platform](docs/platform.md): the settings of each class, the logging,
  Ctrl-C and IPython.
- [Commands on a node](docs/commands.md): `node.run()`, `netns.run()`, the result, the SSH user and sudo.
- [Results, not found and errors](docs/errors.md): the answers of questions and the exceptions.
- [Limits](docs/limits.md): the guards that a caller turns on.
- [Changes and undo](docs/changes.md): the `Handle` of each change, and a cleanup after a crash.
- [The objects](docs/objects.md): the parts of a node, the typed classes, `.raw`, the waits and the probes.
- [Reboots](docs/reboots.md): `node.reboot(via=...)` and the start of a reboot.
- [Network interfaces and devices](docs/network.md): ethtool, VXLAN, sockets, routes, the FDB, neighbors, SR-IOV,
  devlink and Mellanox data.
- [Clients for other systems](docs/clients.md): the rules for a client, OSB, Concourse,
  container images and Debian packages.
- [Installed packages on a node](docs/packages.md): the dpkg database of a node, and the apt history.
- [Checked values](docs/values.md): the values that ktest-api checks before it sends them to a node.
- [Demos](docs/demos.md): the programs in `demos/` and their settings.

## Standards

ktest-api follows these Python standards:

| PEP | What it gives you |
|-----|-------------------|
| [561](https://peps.python.org/pep-0561/) | The package has the `py.typed` marker. Type checkers (ty, mypy, pyright) read its type hints. |
| [484](https://peps.python.org/pep-0484/), [604](https://peps.python.org/pep-0604/) | Each public function has type hints. `T \| None` tells that a question can return None. |
| [586](https://peps.python.org/pep-0586/) | A parameter with a fixed set of values has a `Literal` type, for example the iptables table. |
| [557](https://peps.python.org/pep-0557/) | A returned object is a dataclass. |
| [621](https://peps.python.org/pep-0621/), [639](https://peps.python.org/pep-0639/) | `pyproject.toml` holds the project data and the license (MIT). |
| [735](https://peps.python.org/pep-0735/) | The development tools are in a dependency group (`uv sync` installs them). |
| [282](https://peps.python.org/pep-0282/) | The package logs with the standard `logging` module, to the logger `ktest_api`. |

## Development

```sh
make test    # ty, ruff check, pylint (the checks that ruff and ty do not have), ruff format, unit tests with coverage
make fmt     # format with ruff format
```

### The real-output suite

`make real` calls each public question against your own sites.
It finds the differences between the fakes and real nodes.
It reads only: the clients have `Limits(read_only=True)`.
The sites come from `tests/real/sites.local.yaml`, and git ignores that file.
`make test` does not run the suite.
See [tests/real/README.md](tests/real/README.md).
