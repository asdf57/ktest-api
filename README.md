# ktest-api

ktest-api controls the nodes and the cluster of a Kubernetes site from Python.
It runs commands on the nodes over SSH, applies and reads Kubernetes objects,
waits for nodes and pods, and reboots nodes. It records an undo for each
change. When the session closes, ktest-api undoes the changes, newest first.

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
from ktest_api import NodeSpec

with ktest_api.connect(
    nodes=[NodeSpec("worker-1", address="10.0.0.11"), NodeSpec("worker-2", address="10.0.0.12", port=2222)],
    ssh_user="root",
    ssh_key="~/.ssh/id_ed25519",
) as api:
    node = api.node("worker-1")
    print(node.run("uname -r").stdout)
    node.run("sysctl -w net.ipv4.tcp_keepalive_time=600", undo="sysctl -w net.ipv4.tcp_keepalive_time=7200")
    api.k8s.namespace("demo")              # deleted when the session closes
    api.wait.pods_settled(node, timeout="5m")
# Here the session has undone the changes.
```

ktest-api reads no configuration file. `connect()` takes keywords. `Config` in
`ktest_api/session.py` lists them:

- `kubeconfig`: the default is `$KUBECONFIG`, then `~/.kube/config`.
- `nodes`: the nodes and their addresses (`NodeSpec`: name, address, port, user, SSH options).
- `inventory`, `group`: an Ansible inventory. Its hosts are the nodes. An entry
  in `nodes` changes the inventory entry of the same name.
- Without `nodes` and `inventory`, the nodes come from the cluster (their InternalIP).
- `ssh_key` (one key, or a key for each node), `ssh_user`, `sudo`, `known_hosts`,
  `strict_host_keys`: how to reach the nodes. ktest-api does not check host keys
  unless `strict_host_keys` is true.
- `site`: a complete `Site` object, for the SSH settings that have no keyword
  (`proxy_jump`, `certificate`, `connect_timeout`, `options`).
- `yes`: do not ask on the terminal before a reboot.
- `out`: where the log goes, for example `sys.stderr`. A session prints nothing by default.

Relative paths are relative to the current directory. Only one session can be
open in a process.

The undo journal is in a temporary state directory. If an undo fails, or if
the process stops before the end, the directory stays. Then run:

```sh
ktest-api recover <state directory>
```

A program with its own configuration file (ktest has a site file) reads the
file itself. It gives a mapping to `ktest_api.engine.site.parse()`, and the
`Site` to `connect(site=...)`. `parse()` rejects an unknown key.

## The objects

- `api.nodes`, `api.node(name)`: the nodes. `node.run()`, `node.reboot(via=...)`,
  `node.journal()`, `node.boot_timeline()`, the network methods (`ktest_api.net`).
- `api.k8s`: `apply`, `get`, `list`, `pods`, `namespace`, `label`, `patch`,
  `delete`, `scale`.
- `api.wait`: `node_ready`, `pods_settled`, `new_boot`, `until`.
- `api.ansible.play(...)`: an Ansible play.
- `ktest_api.reboot`: the reboot methods. `ktest_api.ext`: the node extensions.

An `expect_*` method returns an `Expectation`: a name, a result, the node and
the evidence. It records nothing. The program decides what to do with it.

## The HTTP server

`ktest-api serve` gives an HTTP API for a site, with a Swagger page. It needs
the extra `ktest-api[server]` (FastAPI and uvicorn).

```sh
ktest-api serve --inventory hosts.yaml --ssh-key ~/.ssh/id_ed25519      # http://127.0.0.1:8765/docs
make serve ARGS="--inventory hosts.yaml --ssh-key ~/.ssh/id_ed25519"    # the same, from this repository
```

The flags are the keywords of `connect()`: `--kubeconfig`, `--inventory`,
`--group`, `--ssh-user`, `--ssh-key`, `--known-hosts`. `ktest-api serve --help`
lists them.

The server has one session at a time:

1. `POST /session` opens the session.
2. Use the endpoints: `/nodes`, `/nodes/{name}/run`, `/k8s/...`, `/wait/...`.
3. `DELETE /session` undoes the changes and closes the session.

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
