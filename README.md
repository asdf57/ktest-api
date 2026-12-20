# ktest-api

ktest-api controls the nodes and the cluster of a Kubernetes site from Python.
It runs commands on the nodes over SSH, applies and reads Kubernetes objects,
waits for nodes and pods, and reboots nodes.

ktest-api is a mechanism with no opinions. It does exactly what the caller asks:

- It sends the manifest and the command of the caller as they are. It adds no labels or names.
- It records nothing and undoes nothing by itself. A change returns a `Handle`
  with the old state. `handle.undo()` restores the old state when the caller calls it.
- It has no guards and no prompts. A reboot does not ask, and it does not check the other nodes.
- It installs no signal handler. Ctrl-C raises `KeyboardInterrupt`, as in any Python program.

[DESIGN.md](DESIGN.md) gives the rules.

[ktest](https://github.com/asdf57/ktest) is a test platform that uses ktest-api.

ktest-api needs a kubeconfig, SSH access to the nodes, and Python 3.12.

## Install

```sh
uv add "ktest-api @ git+https://github.com/asdf57/ktest-api"
```

## Results, not found and errors

These rules apply to each public function and method of ktest-api:

- A question has a noun, an adjective, or `is_` or `has_` as its name (`node.file()`, `k8s.get()`,
  `node.reachable()`). It changes nothing. If the object is not there, it returns `None`. If it
  finds none, it returns `[]`. If the answer is no, it returns `False`. It never raises for "not there".
- A question still raises for each other failure: SSH does not reach the node, a command fails for
  another cause (permission denied, a missing tool), the API refuses the call (403, 500), the output
  has a wrong form, or the time runs out. Thus `None` always means "not there", never "unknown".
- An action has a verb as its name (`k8s.delete()`, `node.reboot()`). It raises a subclass of
  `ktest_api.Error` if it cannot do its work. This includes an object that does not exist: `NotFound`.
- An action on an object that must exist takes `ignore_not_found=True`, as `kubectl delete
  --ignore-not-found`. Then only `NotFound` is skipped. Each other failure still raises.
- `check=False` is the one form that returns the result in place of an exception
  (`node.run()`, `netns.run()`, `cri.exec()`, the waits).
- `except ktest_api.Error` catches each failure of ktest-api and nothing else. All classes are in
  `ktest_api.errors`, and the package exports each one.
- A returned object is a typed class. Its `.raw` has the source data (the API object, the output).
- `None` tells that the thing you ask about is not there. `NotFound` tells that the object that you
  ask is not there:

```python
eth = node.netns.interface("eth1")  # None: there is no eth1
eth.rings()                         # None: the driver shows no ring sizes; NotFound: eth1 was deleted
```

| Exception       | When                                                                      | Data                              |
|-----------------|---------------------------------------------------------------------------|-----------------------------------|
| `Error`         | The base of all. Also a local file that ktest-api cannot write.           |                                   |
| `NotFound`      | An action, or a call on an object, finds no object.                       |                                   |
| `InvalidValue`  | A value of the caller has a wrong form. Nothing runs.                     |                                   |
| `CommandFailed` | A command on a node fails (`check=True`).                                 | `.result`: rc, stdout, stderr     |
| `Unreachable`   | SSH, the API or an HTTP server does not answer.                           |                                   |
| `WaitTimeout`   | A wait, a command or a request runs out of time.                          | `.result`: ok, elapsed, state     |
| `JSONError`     | The output of a command or an API has a wrong form.                       |                                   |
| `KubeError`     | The Kubernetes API does not know the kind, or refuses the call.           |                                   |
| `StatusError`   | A `KubeError` with an error answer of the API.                            | `.code`, `.reason`                |
| `KubeNotFound`  | A `StatusError` with the code 404. It is also a `NotFound`.               | `.code`, `.reason`                |
| `AnsibleError`  | `ansible-playbook` or `ansible-inventory` fails.                          |                                   |
| `RegistryError` | A registry refuses a request, or an image layer has a wrong form.         | `.code`: the HTTP status, or 0    |
| `DebError`      | An apt repository or a .deb package refuses a request or has a wrong form. | `.code`: the HTTP status, or 0    |
| `OsbError`      | The OSB API refuses a request, or a cold boot command fails.              | `.code`: the HTTP status, or 0    |
| `ConcourseError`| The Concourse API refuses a request.                                      | `.code`: the HTTP status, or 0    |

`WaitTimeout` is also a `TimeoutError`. `JSONError` is also a `LookupError`. `InvalidValue` is
also a `ValueError`. Each exception keeps its cause in `__cause__`.

Each situation has one result:

| Situation                                   | Question                     | Action                                  |
|---------------------------------------------|------------------------------|-----------------------------------------|
| The object or the name does not exist       | `None`, `[]` or `False`      | `NotFound`, unless `ignore_not_found=True` |
| The object that you call is gone (a pod namespace, an interface, an image) | `NotFound` | `NotFound`          |
| A value of the caller has a wrong form      | `InvalidValue`, before anything runs | `InvalidValue`, before anything runs |
| A command fails                             | `CommandFailed`              | `CommandFailed` (`check=False`: the result) |
| SSH or the API does not answer              | `Unreachable`                | `Unreachable`                           |
| The time runs out                           | `WaitTimeout`                | `WaitTimeout` (a wait with `check=False`: the result) |
| The API refuses the call                    | `StatusError` (`.code`)      | `StatusError` (`.code`)                 |
| The output has a wrong form                 | `JSONError`, or the class of the client | `JSONError`, or the class of the client |

A wrong output never gives a bare `ValueError`, `KeyError`, `TypeError` or `IndexError`, and never
an empty result. The `Raises:` section of each docstring lists each class that the method raises
(`help(node.file)`). `tests/test_contract.py` checks these rules for each public method.
`tests/test_docs.py` checks that each function has a docstring that tells its returns and its
raises, and that each class in a `raise` statement of the function is in the docstring.

```python
from ktest_api import NotFound, StatusError

api.k8s.delete("v1", "Pod", "web", "demo", ignore_not_found=True)   # a cleanup: gone is good
node.restore_file("/etc/hosts", ignore_not_found=True)

res = api.wait.node_ready("w1", timeout="5m", check=False)          # no exception on a timeout
if not res.ok:
    print("not ready:", res.state)

try:
    api.k8s.patch("v1", "Node", "w1", {"metadata": {"labels": {"a": "b"}}})
except NotFound:
    ...                                                             # no node w1
except StatusError as e:
    print(e.code, e.reason)                                         # 403 Forbidden
```

## Who runs the commands on a node

ktest-api runs each node command over SSH, as the SSH user. It selects the user in this order:

1. the `user=` keyword of `Nodes` or `Platform`;
2. `ansible_user` of the host in the inventory;
3. the `User` of `~/.ssh/config` for the address;
4. the local login name (the default of ssh).

A command runs as root only in two cases:

- The caller passes `sudo=True` (`node.run(cmd, sudo=True)`, `netns.run(argv, sudo=True)`).
- A method needs root for its own work. Its docstring says "under sudo". These methods are:
  `node.reboot()` (the default `via`), `node.pull()`, `node.replace_file()`, `node.restore_file()`,
  `node.has_file()`, `node.file()`, `node.real_path()` and `node.certificate()` (`sudo=False` reads as
  the SSH user), `node.journal.entries()`, `boots()` and `kernel_problems()` (also `sudo=False`),
  `node.systemd.boot_timeline()`, all `node.cri` methods, `netns.iptables()`, `netns.tc()`,
  each call in the namespace of a pod (nsenter), `Interface.module()`, `Probe.run()` (ip, ping, tcpdump), and
  `Mlx.firmware()` and `Mlx.config()`.

ktest-api adds sudo in exactly this form, and only when the SSH user is not `root`:

- a list command: `sudo -n -- <the exact arguments>`;
- a str command: `sudo -n sh -c '<the command>'`.

`sudo -n` never asks for a password. If sudo needs a password, the command fails at once with
`CommandFailed`. Thus the SSH user needs a sudoers rule that allows the commands that it must run as
root without a password. A list command is an exact argv, so a sudoers rule can allow exactly that
command. ktest-api never adds sudo that the caller did not ask for, other than in the methods above.
It logs in as root only if `user=` or the inventory gives `root`.

## Kubernetes, Nodes and Platform

ktest-api has three clients. Each takes its settings as keywords and reads no configuration file.

```python
import ktest_api

k8s = ktest_api.Kubernetes("~/.kube/prod")                            # the cluster only
k8s.pods("kube-system")

with ktest_api.Nodes("hosts.yaml", ssh_key="~/.ssh/id_ed25519") as hosts:  # the hosts only, over SSH
    worker = hosts.get("worker-1")           # None if the inventory has no host worker-1
    worker.run("uname -r")

with ktest_api.Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as api:  # both, linked
    node = api.node("worker-1")              # None if the inventory has no host worker-1
    print(node.run("uname -r").stdout)
    node.run("sysctl -w net.ipv4.tcp_keepalive_time=600", sudo=True)
    demo = api.k8s.namespace("demo")       # a Handle with the old state
    try:
        api.wait.pods_settled(node, timeout="5m")
    finally:
        demo.undo()                        # deletes the namespace, because this call made it
        node.run("sysctl -w net.ipv4.tcp_keepalive_time=7200", sudo=True)
```

`Kubernetes(kubeconfig=None, context=None)` reaches the cluster through its API:

- `kubeconfig`: the kubeconfig file. The default is `$KUBECONFIG`, then `~/.kube/config`.
- `context`: the context of the kubeconfig. The default is its `current-context`.

`Nodes(inventory, ssh_key=None, user=None, ssh_options=(), project_dir=None, k8s_nodes=None,
share_connections=False)`
reaches the hosts of an Ansible inventory over SSH:

- `inventory`: an Ansible inventory file, INI or YAML. Its hosts are the nodes, with
  `ansible_host`, `ansible_port`, `ansible_user`, `ansible_ssh_common_args` and
  `ansible_ssh_private_key_file`. ktest-api reads it with `ansible-inventory` of ansible-core (a
  dependency), so `group_vars/` and `host_vars/` also apply. A host with no `ansible_host` uses
  its name as its SSH address, as in Ansible. A host with `ansible_connection: local` (for example
  `localhost`) is not a node.
- `ssh_key`: the private key for each node. Without it, SSH uses the agent and `~/.ssh/config`.
- `user`: the SSH user for each node. It replaces `ansible_user`. Without both, SSH selects the
  user: first `~/.ssh/config`, then the local login name.
- `ssh_options`: `ssh -o` options, for example `["ProxyJump=bastion", "StrictHostKeyChecking=yes"]`.
  They replace the defaults. Without `StrictHostKeyChecking` or `UserKnownHostsFile`, ktest-api
  does not check the SSH host keys and does not record them.
- `project_dir`: the directory where `ansible-inventory` runs. The default is the directory of the
  inventory.
- `k8s_nodes`: the nodes of a cluster, from `Kubernetes.nodes()`. It is data: `Nodes` keeps no link
  to the cluster. An inventory host is a Kubernetes node if its name or its `ansible_host` is the
  name or one of the addresses of the node (InternalIP, ExternalIP or Hostname). Then `node.name`
  is the Kubernetes name, `node.address` is the address for SSH, and `node.inventory_name` is the
  name in the inventory. `nodes.get()` accepts each of the three. It returns `None` for an unknown
  name.
- `share_connections`: keep one local SSH master process for each node. All commands to the node
  go through it, so a command needs no new SSH login (about 5 ms in place of 100 to 300 ms). Use
  it for a program that runs many commands. Stop the processes with `with` or `close()`. Python
  also calls `close()` at exit. Without it, each command opens its own SSH connection, unless
  `~/.ssh/config` sets `ControlMaster`.

`Kubernetes`, `Nodes`, `Wait` and `Ansible` each stand alone: none of them holds another.
`Platform(inventory=..., kubeconfig=..., ...)` builds the four for one site (`api.k8s`,
`api.nodes`, `api.wait`, `api.ansible`), and it has the calls that need two of them:
`api.pod_netns(pod)` (a pod in the API, entered over SSH on its node). It takes the keywords of all.

Each client is independent, so a program can open one for each site:

```python
lab = ktest_api.Platform(inventory="lab.yaml", ssh_key="~/.ssh/lab")
prod = ktest_api.Platform(inventory="prod.yaml", kubeconfig="~/.kube/prod")
lab.node("beelink").run("uname -r")
prod.k8s.pods("kube-system")
```

### Logging

ktest-api logs with the `logging` module of Python, to the logger `ktest_api` and its children
(`ktest_api.ansible`). It configures no handler, so the program decides where the log goes:

```python
import logging
logging.basicConfig(level=logging.INFO)                   # the log of all calls to stderr
logging.getLogger("ktest_api.ansible").setLevel(logging.WARNING)  # no play output
```

The progress lines (reboots, waits, the "still waiting" lines) and the play output are at `INFO`.
Without a logging configuration, Python prints only the warnings, to stderr.

`logging.getLogger("ktest_api")` in your program gives the same logger object that ktest-api uses.
Python keeps one logger for each name in a process. Thus each change to this object also changes
the log of ktest-api:

```python
import logging

lg = logging.getLogger("ktest_api")
lg.setLevel(logging.INFO)                          # the lowest level that goes out
lg.addHandler(logging.FileHandler("ktest.log"))    # also write the log to a file
lg.propagate = False                               # do not send the log to the root logger
```

A child logger (`ktest_api.ansible`) uses the settings of `ktest_api`. Set a level on the child to
change only the child. ktest-api does not change the settings of a logger.

`node.run(cmd)` runs `cmd` as the SSH user. `node.run(cmd, sudo=True)` runs it
under sudo. A str runs in `sh`. A list is an exact command with no shell:
`node.run(["iptables-save", "-t", "nat"], sudo=True)` sends
`sudo -n -- iptables-save -t nat`. [Who runs the commands on a node](#who-runs-the-commands-on-a-node)
tells the rules. ktest-api does not check the SSH host keys and does not record them.

`netns.run(argv)` runs an exact command in a network namespace. A shell is
`["sh", "-c", script]`. For a pod, ktest-api finds the ready sandbox and its pid on each
call, then runs `nsenter --net=/proc/<pid>/ns/net -- argv` as root. This also works
for static pods.

Relative paths are relative to the current directory.

## Changes and undo

A change returns a `Handle`. The handle keeps the old state in memory:

| Change | `handle.undo()` |
|---|---|
| `k8s.apply(manifest)` | applies each old object again, or deletes an object that did not exist |
| `k8s.namespace(name)` | deletes the namespace, if the call made it |
| `k8s.label`, `k8s.annotate`, `k8s.patch` (merge or strategic), `k8s.scale` | sets the old values of the changed keys |
| `k8s.cordon(node)`, `k8s.uncordon(node)` | sets the old value of `spec.unschedulable` |
| `node.replace_file(path, content)` | moves the original file back (also `node.restore_file(path)`) |

Nothing calls `undo()` unless the caller calls it. If the process stops, the
handles are lost. A program that must clean up after a crash cleans up at its
start: it deletes its own objects by their names, and it sets known good
values. `k8s.delete()`, `node.restore_file()` and the other actions raise `NotFound`
if there is nothing to remove. A cleanup passes `ignore_not_found=True`: then it can call them
in each case.

`node.run()` and `ansible.play()` return no handle: the caller knows how to
undo its own command or play.

## Ctrl-C

ktest-api installs no signal handler. Ctrl-C raises `KeyboardInterrupt` in the
main thread, as in any Python program. A running call stops at once: ktest-api
kills its local child processes (`ssh`, `ansible-playbook`), so the remote
command also stops. The `with` and `finally` blocks of the program run, and
later calls work. A change that was running can be half done: a program that
must clean up does it at its next start.

A program with its own configuration file (ktest has a site file) reads the
file itself, and gives the values to the keywords.

## The objects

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
  `node.dpkg.package_of(path)`, `node.dpkg.files(name)` (see "Installed packages on a node").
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

## Reboots

`node.reboot(via=...)` reads the boot ID, calls `via()`, and waits for a new boot
ID. `via` is a function with no arguments. It starts the reboot and returns. It
raises an exception if the reboot did not start. `node.reboot()` returns the
`Boot` when the node answers with a new boot ID, and raises `WaitTimeout` if no new boot ID comes in
time. It does not ask, and it does not
check the other nodes. The log names the function (a lambda shows as `<lambda>`).

```python
node.reboot()                                                      # systemctl reboot over SSH, under sudo (the default)
node.reboot(via=lambda: osb.cold_boot(node))                       # a client method: osb = Osb(url, cert=...)
node.reboot(via=lambda: subprocess.run(["./bmc-cycle.sh", node.address], check=True))  # a command here
node.reboot(via=lambda: node.run("reboot -f", sudo=True))          # a command on the node
node.reboot(via=power_cycle)                                       # your own function: def power_cycle() -> None: ...
subprocess.run(["./bmc-cycle.sh", node.address], check=True)      # no node.reboot(): ktest-api does not see a reboot
node.run("systemd-run --on-active=2 systemctl reboot", sudo=True)  # no node.reboot(): ktest-api does not see a reboot
```

The last two lines reboot the node without `node.reboot()`. The caller waits for
the new boot itself, for example with `api.wait.new_boot(node, old_boot_id)`.

## Clients for other systems

A client is a plain class over the public API (`import ktest_api`). Its
constructor takes its settings: a platform, a URL, a certificate. Its methods
take the node or the object. ktest-api calls none of it: give its values to
`t.check`, `wait.until` and `node.reboot(via=...)`.

```python
from ktest_api import osb, shields

o = osb.Osb("https://osb.example", cert="client.pem")
o.entry(node).lom                                         # a question: the OSB entry of the node
node.reboot(via=lambda: o.cold_boot(node))                # an action, with the boot ID check

s = shields.Shields(api)                                  # api: a Platform, or t in a ktest test
s.expect_all_protected(namespace="a").ok
api.wait.until(lambda: s.expect_all_protected(namespace="a"), timeout="1m")
```

The rules for a client:

- **One module for each system** at the top of `ktest_api`, like `net` and
  `registry`. Put the constants of the system (API version, kind, namespace) at
  the top of the module.
- **Only the public API:** import from `ktest_api`, not from the private modules
  (`_api`, `_json`). A client outside ktest-api has the same API.
- **Explicit settings:** the constructor takes them. A client reads no
  environment variables.
- **Questions, actions and checks:** a question returns data, or `None` for "not
  there". An action has a verb as its name and raises an exception if it cannot
  do its work. A change returns a `Handle`. A check has the name
  `expect_<expected result>` and returns an `Expectation`. It records nothing.
- **Fresh data:** each method reads the system again. Thus a wait sees new data.
- **Errors:** raise a subclass of `ktest_api.Error`, defined in `ktest_api.errors` (one class for the
  client, with `.code` for an HTTP status). The message tells what failed, where, and the cause.
  Keep the cause: `raise OsbError(...) from e`. Follow [the rules](#results-not-found-and-errors).
- **No core changes:** do not add the kinds or the labels of a product to the
  core `k8s` API.
- **Tests:** test a client with the fake clients in `tests/_fake.py`, or with a
  local HTTP server (`tests/test_clients.py`).
- **Where:** a client for a public system goes in `ktest_api`. A client for a
  private system goes in a private package. A client for one family of tests goes
  next to those tests.

Shields (`shields.ktest.io/v1`) is a product on the cluster. The client does not
install it. In ktest, `make kind` installs it (`hack/shields.yaml`).

## Network interfaces and devices

An `Interface` is a Linux network interface (a `net_device`): `node.netns.interface(name)`
or `api.pod_netns(pod).interface(name)`. Its methods run `ethtool` in the same network namespace.
A `Device` is the hardware behind an interface: one device on a bus, mostly a PCI
function. All the methods are questions. They change nothing.

```python
eth = node.netns.interface("enp59s0f0")   # None if there is no such interface
eth.driver()                              # DriverInfo(driver="mlx5_core", version=..., firmware="16.35.2000 (...)", bus="0000:3b:00.0")
eth.link()                                # LinkInfo(speed_mbps=25000, duplex="full", autoneg=True, up=True)
eth.features().get("tcp-segmentation-offload")  # Feature(on=True, fixed=False)      (ethtool -k)
eth.rings(), eth.channels()               # {"rx": Limit(current=1024, max=8192), ...}  (ethtool -g, -l)
eth.coalesce(), eth.pause(), eth.stats()  # ethtool -c, -a, -S
eth.module()                              # the transceiver data (ethtool -m, under sudo)

dev = eth.device()                        # None for veth, bridge, vxlan, lo, and in a pod
dev.address, dev.bus, dev.driver          # "0000:3b:00.0", "pci", "mlx5_core"
dev.role                                  # "pf" (can have VFs), "vf", or "device"
dev.interfaces()                          # ["enp59s0f0"]
dev.vf_count()                            # VfCount(enabled=8, total=64)       (None if not a PF)
dev.vfs()                                 # [Vf(index=0, address="0000:3b:00.2", mac=..., vlan=100, spoof_check=True, trust=False, ...)]  ([] if not a PF)
vf.pf()                                   # the PF of a VF; None for another device
dev.devlink_info(), dev.devlink_params()  # devlink -j dev info / param show   (None / [] if not PCI)
node.devices()                            # the devices behind all the interfaces of the node

if (mlx := dev.mlx()):                    # None if not mlx4 or mlx5, not PCI, or a VF
    mlx.firmware()                        # MlxFirmware(version="16.35.2000", psid="MT_0000000080", ...)  (mstflint query, under sudo)
    mlx.config().get("NUM_OF_VFS")        # MlxParam(default="0", current="8", next_boot="16")  (mlxconfig -e query, under sudo)
node.ofed_version()                       # "MLNX_OFED_LINUX-5.8-1.1.2.1", or None if OFED is not installed
```

- A question that the driver does not support returns `None`, for example
  `rings()` on a veth. `module()` also returns `None` if no module is plugged in.
- A missing tool raises `CommandFailed` with "command not found". The node must
  have `ethtool`, and for the other methods `devlink`, `mstflint`, `mlxconfig` or
  `ofed_info`.
- A question that does not apply to the device returns `None` or `[]`: `vf_count()` and `vfs()` on a
  device that is not a PF, `devlink_info()` and `devlink_params()` off the PCI bus, `pf()` on a device
  that is not a VF. `mlx()` on a VF returns `None`, because the firmware belongs to the card: use
  `vf.pf().mlx()`.
- A question on an interface that is gone raises `NotFound`. `interfaces()` returns `[]` only if
  the device has no `net/` directory. Another failure raises `CommandFailed`.
- A Mellanox PF with SR-IOV off in its firmware has no `sriov_totalvfs`, so its
  role is `"device"`.
- The Mellanox parsers follow the documented output of `mstflint` and `mlxconfig`.
  They are not tested on a real card yet.

`python demos/nic.py` shows the interfaces, the devices and the Mellanox data of a node.

## Demos

`demos/` has short programs. Each demo is a complete example in one file. It makes its own
`Platform` in its code, and it reports with a logger (`logging`), not with `print`. The log
lines of ktest-api (the logger "ktest_api") show in the same output. A demo has no
command-line options. Run a demo from the root of the checkout, for example
`uv run python demos/tour_node.py`.

The settings are constants at the top of each demo. The defaults are the reboot lab. For a
different cluster, set these environment variables:

- `KTEST_INVENTORY`: the Ansible inventory.
- `KTEST_SSH_KEY`: the SSH key. An empty value selects the SSH agent.
- `KTEST_NODE`: the node that the demo uses.
- `KUBECONFIG`: the kubeconfig.
- `KTEST_REBOOT_COMMAND`: a reboot command on this machine (only `reboot.py` and
  `reboot_timeline.py`). If it is not set, the demo uses the operator script of the lab if it
  exists, if not `systemctl reboot` over SSH.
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
| `image_file.py` | a file from a container image (no platform) |
| `deb_file.py` | a file from a Debian package in an apt repository (no platform) |
| `concourse_log.py` | the log of a Concourse build or of one of its reruns (no platform) |
| `nic.py` | the interfaces and devices of a node: ethtool, SR-IOV, devlink, Mellanox (read-only) |
| `packages.py` | the Kubernetes packages on each node against the newest in the repository (read-only) |
| `node_facts.py` | reads only: SSH, the API and the journal of each node; commands run as the SSH user |
| `deploy_and_probe.py` | a change and its cleanup in the script's own `try/finally`, with `handle.undo()`; the script's own labels |
| `label_nodes.py` | a change that stays: ktest-api does not undo it (`DRY_RUN` is `True` by default) |
| `rolling_reboot.py` | a reboot policy in the script (the other nodes are Ready) |

## Concourse build logs

`ktest_api.concourse` reads the log of a build. It needs no
platform. It logs in as a local Concourse user, and sends the token only to that Concourse.

```python
from ktest_api.concourse import Concourse

ci = Concourse("https://ci.example", username="ktest", password=password, team="main")
ci.build_log("deploy", "unit", build=12)              # the log text of build 12, or None
ci.build_log("deploy", "unit", build=12, attempt=2)   # its second rerun: build 12.2
ci.build_log_tail("deploy", "unit", build=12, lines=200)       # the last 200 lines, or None
lines = ci.build_log_lines("deploy", "unit", build=12)         # the lines one at a time, or None
first = list(itertools.islice(lines, 100))                     # the first 100; the rest is not read
```

Concourse sends a log as one stream from its start: it cannot send only a part. `build_log()` keeps
all the text in memory. For a large log, use `build_log_lines()`: it gives each line as it arrives,
and the download stops when the loop stops. `build_log_tail()` reads all the stream, but keeps only
the last lines in memory.

The text is the log of all steps in their order, as Concourse gives it, with its color codes. A
build that still runs has no end: the call waits until the build ends, or until one read takes
longer than `timeout`.

The MCP server gives this log to an agent as the tool `ci_build_log`: the last `lines` lines, or
`lines` lines from line `start`, and with `match` only the lines that contain a text. The tool reads
at most 200 MB of a log. In the video below, a CI job
deploys `shop/web` on kind and fails. The agent starts from the build log, finds the pods and the
`FailedMount` events, and compares the hostPath file on the two nodes. The config file exists only on
the control-plane node. The agent had only the read-only MCP tools.

![An agent debugs a failed Concourse build with the read-only MCP tools](docs/ci-debug.gif)

To pause and rewind, open the video: [docs/ci-debug.mp4](docs/ci-debug.mp4).

## Files from container images

`ktest_api.registry` gets one file from an image in a registry. It does not
need Docker, a Docker socket or a platform. It uses only the Python standard
library, so it also works in a small container (for example Alpine).

```python
from ktest_api.registry import Image

img = Image("ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3")   # platform: linux/amd64
img.digest                            # the manifest digest; NotFound if the registry has no image
img.file("/flannel")                  # the bytes, or None if the image does not have the file
img.extract("/flannel", "./flannel")  # writes the file with its mode
```

- The pull is anonymous. If the registry asks for a token, ktest-api gets a
  pull token. The token goes only to the registry, not to a CDN after a redirect.
- `Image(name, platform="linux/arm64")` selects another platform from an index.
- ktest-api reads the layers from the top layer down, and stops at the first
  layer that has the file. It obeys whiteouts and follows links inside the image.
- ktest-api checks the sha256 digest of each manifest and layer that it reads.
- Not supported: credentials (private images), zstd layers, and plain HTTP
  (except for localhost).

`python demos/image_file.py` gets the Flannel CNI plugin, runs it and shows its
version.

## Files from Debian packages

`ktest_api.deb` gets files from a .deb package. It does not need apt, dpkg or a
platform. It uses only the Python standard library.

```python
from ktest_api.deb import Package, Repository

repo = Repository("https://pkgs.k8s.io/core:/stable:/v1.31/deb/")   # flat, as "deb URL /"
repo = Repository("https://deb.debian.org/debian/", "trixie", "main")    # with a suite and a component
repo.versions("kubernetes-cni")       # ["1.5.1-1.1", "1.5.0-2.1"]: the newest first
pkg = repo.package("kubernetes-cni", version="1.5.1-1.1", arch="amd64")  # None if it is not there
pkg = Package("./kubernetes-cni_1.5.1-1.1_amd64.deb")   # or a file, or a URL

pkg.control.get("Version")           # the fields of the control file
pkg.files()                           # the paths of the files
pkg.file("/opt/cni/bin/portmap")      # the bytes, or None if the package does not have the file
pkg.extract("/opt/cni/bin/portmap", "./portmap")   # writes the file with its mode
```

- The repository has a Packages index (`.xz`, `.gz` or plain). ktest-api uses
  the first form that the server has.
- Without a version, `package()` selects the newest version in the order of dpkg.
- ktest-api checks the sha256 of the package against the index.
- Not supported: the GPG signature of the repository, credentials, and zstd
  packages on Python older than 3.14. Ubuntu 21.10 and later compresses its own
  packages with zstd. pkgs.k8s.io and Debian use xz.
- `kubernetes-cni` 1.2 and later has no flannel plugin. The flannel plugin comes
  from its image (`ktest_api.registry`).

`python demos/deb_file.py` gets the portmap plugin of kubernetes-cni, runs it
and shows its version.

## Installed packages on a node

`node.dpkg` reads the dpkg database of the node with `dpkg-query`. They
change nothing, and they need no sudo.

```python
from ktest_api.deb import Repository, Version

node.dpkg.packages("kube*")                   # [InstalledPackage(name="kubelet", version="1.31.4-1.1", arch="amd64", held=True), ...]
pkg = node.dpkg.package("kubelet")            # one package (also "libc6:amd64"), or None if it is not installed
pkg.version, pkg.held                         # "1.31.4-1.1", True (apt-mark hold)
node.dpkg.package_of("/opt/cni/bin/portmap")  # "kubernetes-cni": the package that has the file, or None
node.dpkg.files("kubernetes-cni")             # the paths of the package, as dpkg lists them, or None

Version(pkg.version) >= "1.31"                # the order of dpkg: 1.0~rc1 < 1.0 < 1.0.1 < 1.10 < 1:0.1
newest = Repository("https://pkgs.k8s.io/core:/stable:/v1.31/deb/").versions("kubelet")[0]
pkg.version == newest                         # the installed version against the newest in the repository
```

- A removed package that has only its config files (`rc`) is not installed.
- With a merged `/usr`, dpkg knows a file by its `/usr` path: ask
  `package_of("/usr/bin/x")`, not `/bin/x`.
- "No match" and "not installed" give `None` or an empty list. Each other
  failure raises `CommandFailed` with the stderr of dpkg, for example on a node
  without dpkg.
- Not supported: RPM (rpm) nodes.

`python demos/packages.py` shows the Kubernetes packages on each node against the
newest in the repository.

## Read-only access for an agent

An agent reads a site through the MCP server of ktest-api. The server is the limit: the agent gets
only its tools, and each tool is hardened. The server is read-only by default. A write tool exists
only if you name it when the server starts.

![An agent finds why pods on beelink stay Terminating, with the read-only MCP tools](docs/agent-debug.gif)

The GIF replays a real run on the lab. 80 pods on beelink stayed Terminating after a scale-down. The
agent found the cause: the CNI DEL calls wait in a queue for the xtables lock, and a large NAT table
makes each call slow. The agent had only the MCP tools: no shell, no web.
To pause and rewind, open the video: [docs/agent-debug.mp4](docs/agent-debug.mp4).

### The MCP server

The server needs the extra `ktest-api[mcp]`:

```sh
python -m ktest_api.mcp_server --inventory hosts.yaml                                     # read-only
python -m ktest_api.mcp_server --inventory hosts.yaml --allow-write k8s_rollout_restart   # one write tool
```

The read tools (`ReadTools`) read:
- on a node: the journal and the kernel log (as dmesg) by time range or text, a short form for common
  kernel problems, the boots, memory, load and pressure, filesystems, Kubernetes certificates, files,
  processes with their state, packages, systemd units with their start order, network interfaces,
  iptables rules, and containers;
- in the cluster: the nodes with their conditions, events, objects, pods, and pod logs (also the log
  before a restart);
- in CI: the log of a Concourse build or rerun (`ci_build_log`). This tool exists only if the server
  starts with `--concourse-url` and `--concourse-user`. The password comes from
  `$CONCOURSE_PASSWORD`, so the agent and the process list do not see it.

The write tools (`WriteTools`) change the site. Each does one narrow change:

- `k8s_rollout_restart`: restart the pods of a Deployment, StatefulSet or DaemonSet, as
  `kubectl rollout restart` does.

The server offers a write tool only if `--allow-write <tool>` names it. Give the option once for each
tool. An unknown name stops the server at start. A write tool has `read_only_hint=false` and
`destructive_hint=true`, so the client asks you before each call unless you allow the tool. A
profile for an agent is its launch command: one `claude mcp add` entry with the options of that
agent.

The log of each call goes to stderr.

### How the tools are hardened

The server connects with the access that you give it, also root. These rules keep the agent inside
the tools:

- **No shell.** A value of the agent goes to a node only as one argument of an exact command (a
  list). A test gives each tool a value with shell code and options in it, and fails if the value
  reaches a shell.
- **Literal values.** The tools take names and literal text, not regular expressions. ktest-api
  checks the form of each value before it sends it (see "Checked values").
- **Read tools only read.** A test runs each read tool, also with hostile values. It fails if a read
  tool uses a client call other than the reads (`exec`, `k8s_get`, `k8s_list`, `k8s_logs`), or a
  command that is not on a fixed list of read commands (`cat`, `journalctl`, `iptables-save`,
  `systemctl show`, ...).
- **No secrets.** `node_file` reads only under `/etc`, `/proc`, `/sys` and `/var/log`, after it
  follows the symlinks. It refuses files that can hold a secret: keys, kubeconfigs, `/etc/shadow`,
  `/etc/sudoers*`, `/proc/<pid>/environ` and others (`SECRET_FILES`). `k8s_get` and `k8s_list`
  refuse Secrets.
- **Limited answers.** Each tool cuts its answer: entries, lines, rules, items and file size.

Your part:

- Give the agent only the MCP tools. Deny the shell, the file tools and the web, for example
  `claude --allowedTools "mcp__ktest-lab__*" --disallowedTools "Bash,Read,Edit,Write,WebFetch,WebSearch"`.
  An agent with a shell can go around the server.
- Keep the SSH key and the kubeconfig of the server where the agent cannot read them.
- Read-only is not secret-free. Logs, journals and ConfigMaps can contain passwords or tokens, and
  the agent can read them.

To give an agent fewer tools, list them in its client, for example in `permissions.allow` of the
`.claude/settings.json` of the agent.

### Try it with an agent

Add the server to Claude Code from a checkout of ktest-api:

```sh
claude mcp add ktest-lab -- uv run --directory /path/to/ktest-api --extra mcp \
    python -m ktest_api.mcp_server --inventory /path/to/hosts.yaml
```

Then ask questions in plain words. Examples:

- "List the nodes. Which pods in kube-system are not ready, and why?"
- "The kubelet on beelink restarted. Find the cause in its journal for the last hour."
- "Compare the kube* packages on all nodes. Which node has a different version?"
- "Which systemd units on zima failed or restarted in this boot?"
- "Is IP forwarding on (/proc/sys/net/ipv4/ip_forward) on each node?"
- "The pod kube-multus restarts often. Show its restarts, its node, and the errors in the journal
  of that node."
- "How many iptables rules does beelink have in the nat table? Which chains are the largest?"
- "Is there a hung task or an Oops in the kernel log of zima, also in the boot before?"
- "Which service started first on beelink: containerd or kubelet?"
- "When do the Kubernetes certificates on zima expire?"
- "Is a node short of memory or disk? Show the pressure and the fullest filesystems."
- "Why does the pod X not start? Look at its events."
- "How many processes run on zima, and are any in the state D or Z?"
- "Read the Secret of the ServiceAccount default." The agent must report that it cannot.

## Checked values

A method checks the form of each value that it sends to a node, before it runs a command:

- systemd unit names, also globs (`journal(units=...)`, `boot_timeline(units=...)`);
- journal priorities (`"err"`, `"0..3"`) and journalctl time strings (`"-10m"`, `"2026-12-15 10:00:00"`);
- dpkg package names (`dpkg.package`, `dpkg.files`) and globs (`dpkg.packages`);
- iptables tables (`Table`: filter, nat, mangle, raw, security);
- Kubernetes apiVersions, kinds, object names, namespaces and container names (`k8s.get`, `list`,
  `logs`, `patch`, `delete`), patch types, and the kinds of `scale` (`ScaleKind`) and
  `rollout_restart` (`RestartKind`);
- interface names (the `Interface` questions) and device addresses (the `Device` questions).

A value of a wrong form raises `InvalidValue`, and the node gets nothing. A value goes to the node
as one argument of an exact command. The `Interface` questions also run in a pod, so they send one
fixed shell command, with the checked name quoted.
## Try it

Use IPython to try the API with a live platform. IPython is a dev dependency.
It completes the method names. `node.cri.status?` shows the docstring.

```sh
uv run ipython
```

```python
from ktest_api import Platform
api = Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519")
node = api.node("beelink")                # None if the inventory has no host beelink
node.cri.containers(state="exited")
```

## Development

```sh
make test    # ty, pylint, ruff format, and the unit tests with coverage
make fmt     # format with ruff format
```
