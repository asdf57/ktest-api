# Kubernetes, Nodes and Platform

Back to the [README](../README.md).

Start with one of three classes: `Kubernetes`, `Nodes` or `Platform`.
Each class takes its settings as keywords.
It reads no configuration file.
The [quick start](../README.md#quick-start) shows the three classes.

A program with its own configuration file (ktest has a site file) reads the file itself.
Then it gives the values to the keywords.

## Settings from the environment

The constructors take three settings from the environment if the keyword is not given.
They read no other environment variable.
A program that gives each keyword does not depend on the environment.

| Keyword      | Classes                  | Environment variable | Without both |
|--------------|--------------------------|----------------------|--------------|
| `inventory`  | `Nodes`, `Platform`      | `KTEST_INVENTORY`    | `InvalidValue` |
| `ssh_key`    | `Nodes`, `Platform`      | `KTEST_SSH_KEY`      | no key: the SSH agent and `~/.ssh/config` |
| `kubeconfig` | `Kubernetes`, `Platform` | `KTEST_KUBECONFIG`   | `InvalidValue` |

ktest-api does not read `$KUBECONFIG` or `~/.kube/config`.

A relative file path in a keyword is relative to the current directory.

## Kubernetes

`Kubernetes(kubeconfig=None, *, context=None, limits=None)` reaches the cluster through its API:

- `kubeconfig`: the kubeconfig file. The default is `$KTEST_KUBECONFIG`.
- `context`: the context of the kubeconfig. The default is its `current-context`.
- `limits`: the guards of the client (`ktest_api.Limits`). See [Limits](limits.md).

## Nodes

`Nodes(inventory=None, *, ssh_key=None, user=None, ssh_options=(), project_dir=None, k8s_nodes=None,
share_connections=None, limits=None)` reaches the hosts of an Ansible inventory over SSH.

`inventory`: an Ansible inventory file, INI or YAML.

- The default is `$KTEST_INVENTORY`.
- Its hosts are the nodes.
- ktest-api reads these vars of a host: `ansible_host`, `ansible_port`, `ansible_user`,
  `ansible_ssh_common_args` and `ansible_ssh_private_key_file`.
- ktest-api reads the file with `ansible-inventory` of ansible-core (a dependency).
  Thus `group_vars/` and `host_vars/` also apply.
- A host with no `ansible_host` uses its name as its SSH address, as in Ansible.
- A host with `ansible_connection: local` (for example `localhost`) is not a node.

`ssh_key`: the private key for each node.

- The default is `$KTEST_SSH_KEY`.
- Without both, SSH uses the agent and `~/.ssh/config`.

`user`: the SSH user for each node.

- It replaces `ansible_user`.
- Without `user` and `ansible_user`, SSH selects the user: first `~/.ssh/config`, then the local
  login name.

`ssh_options`: `ssh -o` options, for example `["ProxyJump=bastion", "StrictHostKeyChecking=yes"]`.

- They replace the defaults.
- Without `StrictHostKeyChecking` or `UserKnownHostsFile`, ktest-api does not check the SSH host keys.
  It also does not record them.

`project_dir`: the directory where `ansible-inventory` runs.
The default is the directory of the inventory.

`k8s_nodes`: the nodes of a cluster, from `Kubernetes.nodes()`.

- This value is data: `Nodes` keeps no link to the cluster.
- An inventory host is a Kubernetes node if its name or its `ansible_host` is the name or an address
  of the node (InternalIP, ExternalIP or Hostname).
- Then `node.name` is the Kubernetes name, and `node.address` is the address for SSH.
- `node.inventory_name` is the name in the inventory.
- `nodes.get()` accepts each of the three. For an unknown name, it returns `None`.

`share_connections`: a `ktest_api.SharedConnectionConfig`, or `None` (the default).

- With a `SharedConnectionConfig`, ktest-api keeps one local SSH master process for each node.
- All the commands to the node go through this process.
- Thus a command needs no new SSH login (about 5 ms, not 100 to 300 ms).
- Use it for a program that runs many commands.
- `SharedConnectionConfig(do_preconnect=True)` starts the master process of each node in the
  constructor, for all nodes at the same time. Then the first command is fast too.
- Without `do_preconnect`, a master process starts at the first command to its node.
- A node that is not reachable does not make the constructor fail. The logger `ktest_api` gives a
  warning, and the first command to the node connects directly and reports the failure.
- Stop the processes with `with` or `close()`. Python also calls `close()` at exit.
- `close()` does these steps:
  - It sends SIGTERM to each SSH process of the client: the master processes and the commands that
    run through them now.
  - After 0.5 seconds, it sends SIGKILL to each process that is still there.
  - It removes the temporary directory.
- Thus the end of a `with` block or of the program takes about 0.5 seconds, plus two scans of `/proc`.
  It leaves no process and no directory.
- After `close()`, a command connects directly. No new master process starts.
- Shared connections work on Linux only: `close()` finds the processes in `/proc`. On another system,
  the constructor raises `Error`.
- If the program ends without `close()` (SIGKILL, SIGTERM without a handler, `os._exit()`), the
  temporary directory stays, and a master process stops by itself after one hour without use.
- With `share_connections=None`, each command opens its own SSH connection, unless `~/.ssh/config`
  sets `ControlMaster`.

```python
api = ktest_api.Platform(share_connections=ktest_api.SharedConnectionConfig(do_preconnect=True))
```

`limits`: the guards of the nodes (`ktest_api.Limits`). See [Limits](limits.md).

## Platform

`Kubernetes`, `Nodes`, `Wait` and `Ansible` each stand alone: none of them holds another.

`Platform(inventory=..., kubeconfig=..., ...)` builds the four for one site:
`api.k8s`, `api.nodes`, `api.wait` and `api.ansible`.

- It also has the calls that need two of them: `api.pod_netns(pod)` (a pod in the API, entered over
  SSH on its node).
- It takes the keywords of `Kubernetes` and `Nodes`.
- It gives `k8s_nodes` to `Nodes` itself.
- It gives `limits` to `Kubernetes`, `Nodes` and `Ansible`.

Each class is independent.
Thus a program can open one for each site:

```python
lab = ktest_api.Platform(inventory="lab.yaml", ssh_key="~/.ssh/lab", kubeconfig="~/.kube/lab")
prod = ktest_api.Platform(inventory="prod.yaml", ssh_key="~/.ssh/prod", kubeconfig="~/.kube/prod")
lab.node("beelink").run("uname -r")
prod.k8s.pods("kube-system")
```

## Durations

A parameter of the type `ktest_api.Duration` is a time.

- A number is seconds, for example `90` or `0.5`.
- A string has units: `"90s"`, `"10m"`, `"1h30m"` or `"250ms"`.
- `ktest_api.seconds(d)` gives the seconds of a duration as a float.
- A string of a wrong form raises `InvalidValue`.

## Logging

ktest-api logs with the `logging` module of Python.
It logs to the logger `ktest_api` and its children (`ktest_api.ansible`).
It configures no handler.
Thus the program decides where the log goes:

```python
import logging
logging.basicConfig(level=logging.INFO)                           # the log of all calls to stderr
logging.getLogger("ktest_api.ansible").setLevel(logging.WARNING)  # no play output
logging.getLogger("httpx").setLevel(logging.WARNING)              # no line for each HTTP request
```

The progress lines (reboots, waits, the "still waiting" lines) and the play output are at `INFO`.

Without a logging configuration, Python prints only the warnings, to stderr.

The clients for other systems (registry, deb, Concourse, OSB) use httpx.
httpx logs each request at `INFO` to the logger `httpx`.
ktest-api does not change the logger `httpx`.
The demos set it to `WARNING`.

`logging.getLogger("ktest_api")` in your program gives the logger object that ktest-api uses.
Python keeps one logger for each name in a process.
Thus each change to this object also changes the log of ktest-api:

```python
import logging

lg = logging.getLogger("ktest_api")
lg.setLevel(logging.INFO)                          # the lowest level that goes out
lg.addHandler(logging.FileHandler("ktest.log"))    # also write the log to a file
lg.propagate = False                               # do not send the log to the root logger
```

A child logger (`ktest_api.ansible`) uses the settings of `ktest_api`.
To change only the child, set a level on the child.
ktest-api does not change the settings of a logger.

## Ctrl-C

ktest-api installs no signal handler.

- Ctrl-C raises `KeyboardInterrupt` in the main thread, as in each Python program.
- A running call stops at once.
- ktest-api kills its local child processes (`ssh`, `ansible-playbook`). Thus the remote command
  also stops.
- The `with` and `finally` blocks of the program run, and later calls work.

A change that was running can be half done.
A program that must clean up does the cleanup at its next start.

## Try it

Use IPython to try the API with a live platform.
IPython is a dev dependency.
It completes the method names.
`node.cri.status?` shows the docstring.

```sh
uv run ipython
```

```python
from ktest_api import Platform
api = Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519", kubeconfig="~/.kube/lab")
node = api.node("beelink")                # None if the inventory has no host beelink
node.cri.containers(state="exited")
```
