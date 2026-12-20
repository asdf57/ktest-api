# ktest-api

ktest-api controls the nodes and the cluster of a Kubernetes site from Python. It runs commands
on the nodes over SSH. It applies and reads Kubernetes objects. It waits for nodes and pods, and it
reboots nodes.

ktest-api is a mechanism with no opinions. It does exactly what the caller asks:

- It sends the manifest and the command of the caller as they are. It adds no labels or names.
- It records nothing and undoes nothing by itself. A change returns a `Handle` with the old state.
  `handle.undo()` restores the old state when the caller calls it.
- It has no guards and no prompts. A reboot does not ask, and it does not check the other nodes.
- It installs no signal handler. Ctrl-C raises `KeyboardInterrupt`, as in each Python program.

[DESIGN.md](DESIGN.md) gives the rules.

[ktest](https://github.com/asdf57/ktest) is a test platform that uses ktest-api.

ktest-api needs a kubeconfig, SSH access to the nodes, and Python 3.12.

## Install

```sh
uv add "ktest-api @ git+https://github.com/asdf57/ktest-api"
```

## Quick start

Start with one of three classes. `Kubernetes` reaches the cluster. `Nodes` reaches the hosts over
SSH. `Platform` reaches both, and links them. The example asks a question (`api.node()`), does
actions (`node.run()`, `api.k8s.namespace()`), and undoes a change with its `Handle`.
[Kubernetes, Nodes and Platform](docs/platform.md) tells the settings.

```python
import ktest_api

k8s = ktest_api.Kubernetes("~/.kube/prod")                            # the cluster only
k8s.pods("kube-system")

with ktest_api.Nodes("hosts.yaml", ssh_key="~/.ssh/id_ed25519") as hosts:  # the hosts only, over SSH
    worker = hosts.get("worker-1")           # None if the inventory has no host worker-1
    worker.run("uname -r")

with ktest_api.Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519", kubeconfig="~/.kube/lab") as api:  # both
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

## Results, not found and errors

These rules apply to each public function and method of ktest-api.

### Questions

A question asks about the state and changes nothing.

The name of a question is a noun, an adjective, or a name with `is_` or `has_`.
Examples: `node.file()`, `k8s.get()`, `node.reachable()`.

A question never raises for "not there". It returns one of these answers:

| The question                 | It returns |
|------------------------------|------------|
| finds no object              | `None`     |
| finds no items               | `[]`       |
| has the answer "no"          | `False`    |

A question raises for each other failure. Examples:

- SSH does not reach the node.
- A command fails for a different cause (permission denied, a missing tool).
- The API refuses the call (403, 500).
- The output has a wrong form.
- The time runs out.

Thus `None` always means "not there". It never means "unknown".

A returned object is a typed class.
Its `.raw` field has the source data (the API object, the output).

### Actions

The name of an action is a verb: `k8s.delete()`, `node.reboot()`.

If an action cannot do its work, it raises a subclass of `ktest_api.Error`.

An object that does not exist gives `NotFound`.

### Two keywords

`ignore_not_found=True`: an action on an object that must exist skips only `NotFound`, as `kubectl delete --ignore-not-found`. Each other failure still raises.

`check=False`: the one form that returns the result in place of an exception (`node.run()`, `netns.run()`, `cri.exec()`, the waits).

### None or NotFound

`None` tells that the thing that you ask about is not there.

`NotFound` tells that the object that you call is not there:

```python
eth = node.netns.interface("eth1")  # None: there is no eth1
eth.rings()                         # None: the driver shows no ring sizes; NotFound: eth1 was deleted
```

### One result for each situation

| Situation                                   | Question                     | Action                                  |
|---------------------------------------------|------------------------------|-----------------------------------------|
| The object or the name does not exist       | `None`, `[]` or `False`      | `NotFound`, unless `ignore_not_found=True` |
| The object that you call is gone (a pod namespace, an interface, an image) | `NotFound` | `NotFound`          |
| A value of the caller has a wrong form      | `InvalidValue`, before anything runs | `InvalidValue`, before anything runs |
| A command fails                             | `CommandFailed`              | `CommandFailed` (`check=False`: the result) |
| SSH, the API or an HTTP server does not answer | `Unreachable`             | `Unreachable`                           |
| The time runs out                           | `WaitTimeout`                | `WaitTimeout` (a wait with `check=False`: the result) |
| The API refuses the call                    | `StatusError` (`.code`)      | `StatusError` (`.code`)                 |
| The output has a wrong form                 | `JSONError`, or the class of the client | `JSONError`, or the class of the client |

A wrong output never gives a bare `ValueError`, `KeyError`, `TypeError` or `IndexError`.

A wrong output never gives an empty result.

### The exceptions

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
| `Refused`       | The `Limits` of a client refuse a call. Nothing is sent.                  |                                   |
| `AnsibleError`  | `ansible-playbook` or `ansible-inventory` fails.                          |                                   |
| `RegistryError` | A registry refuses a request, or an image layer has a wrong form.         | `.code`: the HTTP status, or 0    |
| `DebError`      | An apt repository or a .deb package refuses a request or has a wrong form. | `.code`: the HTTP status, or 0    |
| `OsbError`      | The OSB API refuses a request, or a cold boot command fails.              | `.code`: the HTTP status, or 0    |
| `ConcourseError`| The Concourse API refuses a request.                                      | `.code`: the HTTP status, or 0    |

`except ktest_api.Error` catches each failure of ktest-api and nothing else.

All the classes are in `ktest_api.errors`. The package exports each class.

`WaitTimeout` is also a `TimeoutError`.
`JSONError` is also a `LookupError`.
`InvalidValue` is also a `ValueError`.

Each exception keeps its cause in `__cause__`.

The `Raises:` section of each docstring lists each class that the method raises (`help(node.file)`).

### Example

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

### How the tests check this

`tests/test_contract.py` checks these rules for each public method.

`tests/test_docs.py` checks that each function has a docstring that tells its returns and its raises.
It also checks that the docstring has each class in a `raise` statement of the function.

## Who runs the commands on a node

### Which user

ktest-api runs each node command over SSH, as the SSH user. It selects the user in this order:

1. the `user=` keyword of `Nodes` or `Platform`;
2. `ansible_user` of the host in the inventory;
3. the `User` of `~/.ssh/config` for the address;
4. the local login name (the default of ssh).

ktest-api logs in as root only if `user=` or the inventory gives `root`.

### When root is used

A command runs as root only in two cases:

- The caller gives `sudo=True` (`node.run(cmd, sudo=True)`, `netns.run(argv, sudo=True)`).
- A method needs root for its own work. Its docstring says "under sudo".

ktest-api adds sudo only when the SSH user is not `root`. It adds sudo in exactly this form:

- a list command: `sudo -n -- <the exact arguments>`;
- a str command: `sudo -n sh -c '<the command>'`.

`sudo -n` never asks for a password.
If sudo needs a password, the command fails at once with `CommandFailed`.
Thus the SSH user needs a sudoers rule without a password for each command that must run as root.

A list command is an exact argv. Thus a sudoers rule can allow exactly that command.

The methods of ktest-api send only list commands, with one exception.
`Probe.run()` starts tcpdump on each interface of the target namespace at the same time.
It sends one fixed shell script (`net.TCPDUMP_EACH`) with `sh -c`.
The values go to the script as arguments, not as parts of the text.
One SSH session for each interface can go over the `MaxSessions` limit of sshd.

### The methods that use sudo

ktest-api adds sudo only when the caller asks for it, or in these methods:

- `node.reboot()` (the default `via`)
- `node.pull()`
- `node.replace_file()`, `node.restore_file()`, `node.has_file()`
- `node.real_path()`, `node.certificate()` (`sudo=False` reads as the SSH user)
- `node.file()` only with `sudo=True`
- `node.journal.entries()`, `boots()`, `kernel_problems()` (also `sudo=False`)
- `node.systemd.boot_timeline()`
- all the `node.cri` methods
- `netns.iptables()`, `netns.tc()`
- each call in the namespace of a pod (nsenter)
- `Interface.module()`
- `Probe.run()` (ip, ping, tcpdump)
- `Mlx.firmware()`, `Mlx.config()`

## Logging

ktest-api logs with the `logging` module of Python, to the logger `ktest_api` and its children
(`ktest_api.ansible`). It configures no handler. Thus the program decides where the log goes:

```python
import logging
logging.basicConfig(level=logging.INFO)                   # the log of all calls to stderr
logging.getLogger("ktest_api.ansible").setLevel(logging.WARNING)  # no play output
```

The progress lines (reboots, waits, the "still waiting" lines) and the play output are at `INFO`.
Without a logging configuration, Python prints only the warnings, to stderr.

`logging.getLogger("ktest_api")` in your program gives the logger object that ktest-api uses.
Python keeps one logger for each name in a process. Thus each change to this object also changes
the log of ktest-api:

```python
import logging

lg = logging.getLogger("ktest_api")
lg.setLevel(logging.INFO)                          # the lowest level that goes out
lg.addHandler(logging.FileHandler("ktest.log"))    # also write the log to a file
lg.propagate = False                               # do not send the log to the root logger
```

A child logger (`ktest_api.ansible`) uses the settings of `ktest_api`. To change only the child,
set a level on the child. ktest-api does not change the settings of a logger.

## Ctrl-C

ktest-api installs no signal handler. Ctrl-C raises `KeyboardInterrupt` in the main thread, as in
each Python program. A running call stops at once. ktest-api kills its local child processes
(`ssh`, `ansible-playbook`), so the remote command also stops. The `with` and `finally` blocks of
the program run, and later calls work. A change that was running can be half done. A program that
must clean up does the cleanup at its next start.

## Limits

ktest-api has no guards unless the caller turns them on with `ktest_api.Limits`.
The caller selects the values.
ktest-api enforces them, and raises `Refused` before it sends anything.
[Limits](docs/platform.md#limits) tells each field.

Limits does not make `node.run()` safe.
ktest-api cannot judge an arbitrary command.
A consumer that must be safe never gives `node.run()` to its users.

## Tools for an agent

[ktest-mcp](https://github.com/asdf57/ktest-mcp) is an MCP server that gives an agent read tools on
a site. It is a consumer of ktest-api, as ktest is. It uses only the public API of ktest-api.
ktest-mcp selects the `Limits` of its profile.
ktest-api enforces them.
ktest-mcp decides which methods an agent can reach: never `node.run()`.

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

## Reference

- [Kubernetes, Nodes and Platform](docs/platform.md): the settings of each class, `node.run()`,
  `netns.run()`, and IPython.
- [Changes and undo](docs/changes.md): the `Handle` of each change, and a cleanup after a crash.
- [The objects](docs/objects.md): the parts of a node, the typed classes, and `.raw`.
- [Reboots](docs/reboots.md): `node.reboot(via=...)` and the start of a reboot.
- [Network interfaces and devices](docs/network.md): ethtool, SR-IOV, devlink and Mellanox data.
- [Clients for other systems](docs/clients.md): the rules for a client, OSB, Shields, Concourse,
  container images and Debian packages.
- [Installed packages on a node](docs/packages.md): the dpkg database of a node.
- [Checked values](docs/values.md): the values that ktest-api checks before it sends them to a node.
- [Demos](docs/demos.md): the programs in `demos/` and their settings.

## Development

```sh
make test    # ty, pylint, ruff format, and the unit tests with coverage
make fmt     # format with ruff format
```
