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

## Quick start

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

## Logging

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

## Ctrl-C

ktest-api installs no signal handler. Ctrl-C raises `KeyboardInterrupt` in the
main thread, as in any Python program. A running call stops at once: ktest-api
kills its local child processes (`ssh`, `ansible-playbook`), so the remote
command also stops. The `with` and `finally` blocks of the program run, and
later calls work. A change that was running can be half done: a program that
must clean up does it at its next start.

## Tools for an agent

[ktest-mcp](https://github.com/asdf57/ktest-mcp) is an MCP server that gives an agent read tools on a
site. It is a consumer of ktest-api, as ktest is, and it uses only the public API of ktest-api.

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

- [Kubernetes, Nodes and Platform](docs/platform.md)
- [Changes and undo](docs/changes.md)
- [The objects](docs/objects.md)
- [Reboots](docs/reboots.md)
- [Network interfaces and devices](docs/network.md)
- [Clients for other systems](docs/clients.md)
- [Installed packages on a node](docs/packages.md)
- [Checked values](docs/values.md)
- [Demos](docs/demos.md)

## Development

```sh
make test    # ty, pylint, ruff format, and the unit tests with coverage
make fmt     # format with ruff format
```
