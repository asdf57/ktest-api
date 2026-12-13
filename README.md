# ktest-api

ktest-api controls the nodes and the cluster of a Kubernetes site from Python.
It runs commands on the nodes over SSH, applies and reads Kubernetes objects,
waits for nodes and pods, and reboots nodes.

ktest-api is a mechanism with no opinions. It does exactly what the caller asks:

- It sends the manifest and the command of the caller as they are. It adds no labels or names.
- It records nothing and undoes nothing by itself. A change returns a `Handle`
  with the old state. `handle.undo()` restores the old state when the caller calls it.
- It has no guards and no prompts. A reboot does not ask, and it does not check the other nodes.
- It installs no signal handler. The caller stops it with `interrupt()` or `cancel()`.

[DESIGN.md](DESIGN.md) gives the rules.

[ktest](https://github.com/asdf57/ktest) is a test platform that uses ktest-api.

ktest-api needs a kubeconfig, SSH access to the nodes, and Python 3.12.

## Install

```sh
uv add "ktest-api @ git+https://github.com/asdf57/ktest-api"
uv add "ktest-api[server] @ git+https://github.com/asdf57/ktest-api"   # with the HTTP server
```

## A session

```python
import ktest_api

with ktest_api.connect(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as api:
    node = api.node("worker-1")
    print(node.run("uname -r").stdout)
    node.run("sysctl -w net.ipv4.tcp_keepalive_time=600", sudo=True)
    demo = api.k8s.namespace("demo")       # a Handle with the old state
    try:
        api.wait.pods_settled(node, timeout="5m")
    finally:
        demo.undo()                        # deletes the namespace, because this call made it
        node.run("sysctl -w net.ipv4.tcp_keepalive_time=7200", sudo=True)
# close() only stops the local SSH connections. It changes nothing on the site.
```

ktest-api reads no configuration file. A site has three items and an optional SSH user.
`connect()` takes them as keywords:

- `kubeconfig`: the cluster. The default is `$KUBECONFIG`, then `~/.kube/config`.
- `inventory` (required): an Ansible inventory file, INI or YAML. Its hosts are
  the nodes, with `ansible_host`, `ansible_port`, `ansible_user`,
  `ansible_ssh_common_args` and `ansible_ssh_private_key_file`. ktest-api reads
  it with `ansible-inventory` of ansible-core (a dependency), so `group_vars/`
  and `host_vars/` also apply. The cluster does not add nodes. It only tells
  which nodes are in it.
- `ssh_key`: the private key for each node. Without it, SSH uses the agent and
  `~/.ssh/config`.
- `user`: the SSH user for each node. It replaces `ansible_user`. Without it,
  ktest-api uses `ansible_user`. Without both, SSH selects the user: first
  `~/.ssh/config`, then the local login name.

One keyword is not about the site:

- `out`: where the log goes, for example `sys.stderr`. By default, a session prints nothing.

`node.run(cmd)` runs `cmd` as the SSH user. `node.run(cmd, sudo=True)` runs it
under sudo. A method that needs root for its own work uses sudo, and its
docstring tells this: for example `node.journal()`, `node.replace_file()`,
`pod.run()` and the network probes. ktest-api does not check the SSH host keys
and does not record them.

Relative paths are relative to the current directory. Only one session can be
open in a process.

## Changes and undo

A change returns a `Handle`. The handle keeps the old state in memory:

| Change | `handle.undo()` |
|---|---|
| `k8s.apply(manifest)` | applies each old object again, or deletes an object that did not exist |
| `k8s.namespace(name)` | deletes the namespace, if the call made it |
| `k8s.label`, `k8s.annotate`, `k8s.patch` (merge or strategic), `k8s.scale` | sets the old values of the changed keys |
| `node.cordon()`, `node.uncordon()` | sets the old value of `spec.unschedulable` |
| `node.replace_file(path, content)` | moves the original file back (also `node.restore_file(path)`) |

Nothing calls `undo()` unless the caller calls it. If the process stops, the
handles are lost. A program that must clean up after a crash cleans up at its
start: it deletes its own objects by their names, and it sets known good
values. `k8s.delete()` and `node.restore_file()` do nothing if there is
nothing to remove. Thus a cleanup can call them in each case.

`node.run()` and `ansible.play()` return no handle: the caller knows how to
undo its own command or play.

## Stop a session

ktest-api installs no signal handler. A program stops the calls in two ways:

- `api.interrupt()`: the running call runs to completion, then raises
  `Cancelled` one time. Later calls work, for example in a `finally` block.
- `api.cancel()`: the running call ends at once (its remote command is
  killed), and each later call raises `Cancelled`.

A typical signal handler calls `interrupt()` on the first Ctrl-C and `cancel()`
on the second. `ktest_api.in_call()` tells if the thread is in a call of
ktest-api: a handler that raises its own exception raises it only outside a
call. `Cancelled` derives from `BaseException`, so `except Exception` does not
catch it.

A program with its own configuration file (ktest has a site file) reads the
file itself. It gives a mapping to `ktest_api.engine.site.parse()`, and the
`Site` to `connect(site=...)`. A `Site` has more SSH settings (`proxy_jump`,
`certificate`, host key checks). `parse()` rejects an unknown key.

## The objects

- `api.nodes`, `api.node(name)`: the nodes. `node.run()`, `node.reboot(via=...)`,
  `node.journal()`, `node.boot_timeline()`, the network methods (`ktest_api.net`).
- `api.k8s`: `apply`, `get`, `list`, `pods`, `namespace`, `label`, `patch`,
  `delete`, `scale`.
- `api.wait`: `node_ready`, `pods_settled`, `new_boot`, `until`.
- `api.ansible.play(...)`: an Ansible play.
- `ktest_api.reboot`: the reboot methods. `ktest_api.ext`: the extensions.
- `ktest_api.registry`: files from container images (no session).

An `expect_*` method returns an `Expectation`: a name, a result, the node and
the evidence. It records nothing. The program decides what to do with it.

## Extensions

An extension adds the methods of one product or one system to the API. A node
extension wraps a node (`Osb(node)`). A cluster extension wraps the API, for a
product on the cluster (`Shields(api)`):

```python
from ktest_api.ext.shields import Shields

shields = Shields(api)
shields.expect_all_protected(namespace="a").ok
api.wait.until(lambda: shields.expect_all_protected(namespace="a"), timeout="1m")
```

[src/ktest_api/ext/README.md](src/ktest_api/ext/README.md) tells how to write
and use an extension.

## Demos

`demos/` has short programs. Each one opens a session and prints a result line
for each check (`report()` in `demos/lab.py`). Run a demo from the root of the
checkout, for example `uv run python demos/tour_node.py`.

The defaults are the reboot lab. For a different cluster, set
`KTEST_INVENTORY`, `KTEST_SSH_KEY`, `KUBECONFIG` and `KTEST_NODE`.
`demos/lab.py` describes each variable.
The scripts `node_facts.py`, `deploy_and_probe.py`, `label_nodes.py` and
`rolling_reboot.py` do not use `lab.py`. They take `--inventory` and `--ssh-key`.
Each is a plain program that acts on a site.

| Demo | Shows |
|---|---|
| `tour_node.py` | files, sysctls, units, the API object of a node, a command on all nodes, sudo |
| `tour_network.py`, `tour_containers.py` | the network state and the containers of a node (read-only) |
| `journal.py` | journal entries with filters |
| `node_report.py`, `boot_story.py` | a node report; the milestones of a boot |
| `pod_latency.py`, `network_check.py` | a change in a pod network namespace; network checks |
| `reboot.py` | one reboot, step by step |
| `reboot_methods.py` | reboot methods: a custom one, and a failed one |
| `reboot_timeline.py` | a reboot and the recovery times |
| `extension.py` | a node extension |
| `crd_extension.py` | a cluster extension: Shields, a product on the cluster (it must be installed) |
| `k8s_objects.py` | a namespace, labels, annotations and scale, with `handle.undo()` |
| `image_file.py` | a file from a container image (no session) |
| `node_facts.py` | reads only: SSH, the API and the journal of each node; commands run as the SSH user |
| `deploy_and_probe.py` | a change and its cleanup in the script's own `try/finally`, with `handle.undo()`; the script's own labels |
| `label_nodes.py` | a change that stays: ktest-api does not undo it |
| `rolling_reboot.py` | a reboot policy in the script (the other nodes are Ready); the script's own signal handler with `interrupt()` and `cancel()` |
| `server.sh` | the HTTP server, step by step with curl |

## Files from container images

`ktest_api.registry` gets one file from an image in a registry. It does not
need Docker, a Docker socket or a session. It uses only the Python standard
library, so it also works in a small container (for example Alpine).

```python
from ktest_api.registry import Image

img = Image("ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3")   # platform: linux/amd64
img.digest                            # the manifest digest for the platform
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

`python demos/image_file.py [IMAGE] [PATH]` gets the Flannel CNI plugin, runs
it and shows its version.

## Errors

A method is a question or an action:

- A question returns the answer. It does not raise for "no" or "not there".
  For example, `node.reachable()` returns `False`, and `node.file()` returns
  `None` for a file that does not exist.
- An action raises an exception if it cannot do its work. For example:
  `node.run()`, `k8s.apply()`, `node.reboot()`, `wait.node_ready()`.
- Some actions have a form that does not raise: `run(check=False)` and
  `wait.node_ready(on_timeout="return")`.

Each exception of ktest-api is a subclass of `KtestError`:

| Exception       | When                                                     | Data                            |
|-----------------|----------------------------------------------------------|---------------------------------|
| `CommandFailed` | A command exits with a code other than 0 (`check=True`). | `.result`: rc, stdout, stderr   |
| `WaitTimeout`   | A wait runs out of time.                                 | `.result.state`: the last state |
| `SiteError`     | The kubeconfig or the inventory is not valid.            |                                 |
| `JSONError`     | A JSON path is missing or has another type.              |                                 |
| `RegistryError` | A registry does not give an image or a file.             | `.status`: the HTTP status      |

`WaitTimeout` is also a `TimeoutError`. `JSONError` is also a `LookupError`.
`Cancelled` is not a `KtestError`. It derives from `BaseException`. See "Stop a session".

## The HTTP server

`ktest-api serve` gives an HTTP API for a site, with a Swagger page. It needs
the extra `ktest-api[server]` (FastAPI and uvicorn).

```sh
ktest-api serve --inventory hosts.yaml --ssh-key ~/.ssh/id_ed25519      # http://127.0.0.1:8765/docs
make serve ARGS="--inventory hosts.yaml --ssh-key ~/.ssh/id_ed25519"    # the same, from this repository
```

The flags are the keywords of `connect()`: `--kubeconfig`, `--inventory`
(required), `--ssh-key` and `--user`.

The server has one session at a time:

1. `POST /session` opens the session.
2. Use the endpoints: `/nodes`, `/nodes/{name}/run`, `/k8s/...`, `/wait/...`.
3. `DELETE /session` closes the session. It changes nothing on the site.

When the server stops, it closes the open session. A failed command is not an
HTTP error: see `rc` in the result. A wait that times out gives `ok: false`.

The server listens on 127.0.0.1. To listen on a different address, set
`KTEST_API_TOKEN` first. Then each request must send
`Authorization: Bearer <token>`. The Swagger page has an "Authorize" button for
the token.

`demos/server.sh NODE` shows each step with curl. In ktest, `make kind-api`
starts the server for the temporary kind cluster of ktest.

## Development

```sh
make test    # ty, pylint, yapf, and the unit tests with coverage
make fmt     # format with yapf
```
