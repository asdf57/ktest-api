# Kubernetes, Nodes and Platform

Back to the [README](../README.md).

Start with one of three classes: `Kubernetes`, `Nodes` or `Platform`. Each class takes its
settings as keywords. It reads no configuration file. The [quick start](../README.md#quick-start)
shows the three classes.

A program with its own configuration file (ktest has a site file) reads the file itself. Then it
gives the values to the keywords.

## Settings from the environment

The constructors take three settings from the environment if the keyword is not given. They read no
other environment variable. A program that gives each keyword does not depend on the environment.

| Keyword      | Classes               | Environment variable | Without both                         |
|--------------|-----------------------|----------------------|--------------------------------------|
| `inventory`  | `Nodes`, `Platform`   | `KTEST_INVENTORY`    | `InvalidValue`                       |
| `ssh_key`    | `Nodes`, `Platform`   | `KTEST_SSH_KEY`      | no key: the SSH agent and `~/.ssh/config` |
| `kubeconfig` | `Kubernetes`, `Platform` | `KTEST_KUBECONFIG` | `InvalidValue`                       |

## Kubernetes

`Kubernetes(kubeconfig=None, *, context=None, limits=None)` reaches the cluster through its API:

- `kubeconfig`: the kubeconfig file. The default is `$KTEST_KUBECONFIG`. ktest-api does not read
  `$KUBECONFIG` or `~/.kube/config`.
- `context`: the context of the kubeconfig. The default is its `current-context`.
- `limits`: the guards of the client (`ktest_api.Limits`). See [Limits](#limits).

## Nodes

`Nodes(inventory=None, *, ssh_key=None, user=None, ssh_options=(), project_dir=None, k8s_nodes=None,
share_connections=False, limits=None)` reaches the hosts of an Ansible inventory over SSH:

- `inventory`: an Ansible inventory file, INI or YAML. The default is `$KTEST_INVENTORY`. Its hosts are the nodes, with
  `ansible_host`, `ansible_port`, `ansible_user`, `ansible_ssh_common_args` and
  `ansible_ssh_private_key_file`. ktest-api reads the file with `ansible-inventory` of ansible-core
  (a dependency). Thus `group_vars/` and `host_vars/` also apply. A host with no `ansible_host`
  uses its name as its SSH address, as in Ansible. A host with `ansible_connection: local` (for
  example `localhost`) is not a node.
- `ssh_key`: the private key for each node. The default is `$KTEST_SSH_KEY`. Without both, SSH uses
  the agent and `~/.ssh/config`.
- `user`: the SSH user for each node. It replaces `ansible_user`. Without `user` and
  `ansible_user`, SSH selects the user: first `~/.ssh/config`, then the local login name.
- `ssh_options`: `ssh -o` options, for example
  `["ProxyJump=bastion", "StrictHostKeyChecking=yes"]`. They replace the defaults. Without
  `StrictHostKeyChecking` or `UserKnownHostsFile`, ktest-api does not check the SSH host keys. It
  also does not record them.
- `project_dir`: the directory where `ansible-inventory` runs. The default is the directory of the
  inventory.
- `k8s_nodes`: the nodes of a cluster, from `Kubernetes.nodes()`. This value is data: `Nodes` keeps
  no link to the cluster. An inventory host is a Kubernetes node if its name or its `ansible_host`
  is the name or an address of the node (InternalIP, ExternalIP or Hostname). Then `node.name` is
  the Kubernetes name, and `node.address` is the address for SSH. `node.inventory_name` is the name
  in the inventory. `nodes.get()` accepts each of the three. For an unknown name, it returns
  `None`.
- `share_connections`: keep one local SSH master process for each node. All the commands to the
  node go through this process. Thus a command needs no new SSH login (about 5 ms, not 100 to 300
  ms). Use it for a program that runs many commands. Stop the processes with `with` or `close()`.
  Python also calls `close()` at exit. Without `share_connections`, each command opens its own SSH
  connection, unless `~/.ssh/config` sets `ControlMaster`.
- `limits`: the guards of the nodes (`ktest_api.Limits`). See [Limits](#limits).

## Platform

`Kubernetes`, `Nodes`, `Wait` and `Ansible` each stand alone: none of them holds another.
`Platform(inventory=..., kubeconfig=..., ...)` builds the four for one site (`api.k8s`,
`api.nodes`, `api.wait`, `api.ansible`). It also has the calls that need two of them:
`api.pod_netns(pod)` (a pod in the API, entered over SSH on its node). It takes the keywords of
`Kubernetes` and `Nodes`. It gives `k8s_nodes` to `Nodes` itself. `limits` goes to `Kubernetes`
and to `Nodes`.

Each class is independent. Thus a program can open one for each site:

```python
lab = ktest_api.Platform(inventory="lab.yaml", ssh_key="~/.ssh/lab", kubeconfig="~/.kube/lab")
prod = ktest_api.Platform(inventory="prod.yaml", ssh_key="~/.ssh/prod", kubeconfig="~/.kube/prod")
lab.node("beelink").run("uname -r")
prod.k8s.pods("kube-system")
```

## Limits

ktest-api has no guards by itself.
A caller turns guards on with `ktest_api.Limits`.
The caller selects the values.
ktest-api enforces them.

`Limits()` is no limit: each field is off.
`None` (or `False`, or `()`) is no limit for one field.

```python
limits = ktest_api.Limits(
    read_only=True,
    kinds=frozenset({"Pod", "Node", "Event"}),
    allowed_file_paths=("/etc/", "/var/log/", "/proc/meminfo"),
    exclude_file_paths=("/etc/shadow*", "*.key"),
    max_file_bytes=65536,
    max_items=500,
    max_entries=1000,
    max_log_bytes=1 << 20,
    max_seconds=30,
)
api = ktest_api.Platform(limits=limits)
```

| Field | Where | Effect |
|-------|-------|--------|
| `read_only` | each Kubernetes request | Refuses each method other than GET. Refuses a GET of `exec`, `attach`, `portforward` and `proxy`. |
| `kinds` | each Kubernetes request for an object | Refuses each other kind. A pod log is of the kind `Pod`. |
| `allowed_file_paths` | `node.file()` | Reads only these paths (see below). |
| `exclude_file_paths` | `node.file()` | Refuses a path that matches a glob (fnmatch, `*` also matches `/`). The match ignores case. |
| `max_file_bytes` | `node.file()` | Reads at most this many bytes. `.truncated` tells if the file is longer. |
| `max_items` | each Kubernetes list (`list`, `pods`, `nodes`, `events`) | The API limit is the smaller of `limit` and `max_items`. |
| `max_entries` | `node.journal.entries()`, `kernel_problems()` | `journalctl -n` is the smaller of `limit` and `max_entries`. |
| `max_log_bytes` | `k8s.logs()` | `limitBytes` is the smaller of `limit_bytes` and `max_log_bytes`. |
| `max_seconds` | each node command (also `node.run()`), each Kubernetes request | The timeout is the smaller of the timeout of the call and `max_seconds`. |

A refused call raises `Refused`.
The client sends nothing then.

A value of the caller over a limit is not an error.
ktest-api uses the limit.

An entry of `exclude_file_paths` is an fnmatch glob: `*` also matches `/`.

An entry of `allowed_file_paths` has one of two forms:

- A directory ends with `/`. The path must be under it.
- A file does not end with `/`. The path must be the same.

With `allowed_file_paths` or `exclude_file_paths`, `node.file()` does these steps:

1. The path must be absolute and normalized: no `.`, `..` or `//`.
2. The limits must allow the path.
3. `realpath -e -- <path>` resolves the path on the node.
4. The limits must also allow the real path. Thus a symlink cannot lead to a path that the limits refuse.

With `max_file_bytes`, the read is `timeout -k 2 <timeout> head -c <max_file_bytes + 1> -- <path>`.
`<timeout>` is the `timeout` of `node.file()`, at most `max_seconds`.
`-k 2` is the time between SIGTERM and SIGKILL on the node.
The node ends a read that blocks, for example a FIFO.

`max_seconds` caps the local timeout of the other node commands.
ktest-api does not wrap them in `timeout` on the node.
When the local timeout ends, ktest-api kills the local ssh client.
The readers of the output stop at most 2 s later, also if the SSH master holds the pipe open.

### What Limits does not do

Limits does not make `node.run()` safe.
ktest-api cannot judge an arbitrary command.
A consumer that must be safe never gives `node.run()` to its users.

This is the line between ktest-api and a consumer such as ktest-mcp:

- ktest-api guards the Kubernetes requests, the file reads and the sizes.
- The consumer decides which methods its users can call.

Limits has no effect on Ansible, on `node.certificate()` and on the other node methods.
Each of them runs a fixed command.

## Commands

`node.run(cmd)` runs `cmd` as the SSH user. `node.run(cmd, sudo=True)` runs it under sudo. A str
runs in `sh`. A list is an exact command with no shell:
`node.run(["iptables-save", "-t", "nat"], sudo=True)` sends `sudo -n -- iptables-save -t nat`.
[Who runs the commands on a node](../README.md#who-runs-the-commands-on-a-node) tells the rules.

`netns.run(argv)` runs an exact command in a network namespace. For a shell, use
`["sh", "-c", script]`. For a pod, ktest-api finds the ready sandbox and its pid on each call. Then
it runs `nsenter --net=/proc/<pid>/ns/net -- argv` as root. This also works for static pods.

A relative path is relative to the current directory.

## Try it

Use IPython to try the API with a live platform. IPython is a dev dependency. It completes the
method names. `node.cri.status?` shows the docstring.

```sh
uv run ipython
```

```python
from ktest_api import Platform
api = Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519", kubeconfig="~/.kube/lab")
node = api.node("beelink")                # None if the inventory has no host beelink
node.cri.containers(state="exited")
```
