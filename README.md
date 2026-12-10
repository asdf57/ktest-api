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

with ktest_api.connect(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as api:
    node = api.node("worker-1")
    print(node.run("uname -r").stdout)
    node.run("sysctl -w net.ipv4.tcp_keepalive_time=600", undo="sysctl -w net.ipv4.tcp_keepalive_time=7200")
    api.k8s.namespace("demo")              # deleted when the session closes
    api.wait.pods_settled(node, timeout="5m")
# Here the session has undone the changes.
```

`connect()` takes the pieces of a site as keywords, or a site with `site=`.
`Config` in `ktest_api/session.py` lists the keywords:

- `inventory`: an Ansible inventory. Its hosts are the nodes.
- `kubeconfig`: the default is `$KUBECONFIG`, then `~/.kube/config`.
- `ssh_key`, `ssh_user`, `sudo`: how to reach the nodes.
- `yes`: do not ask on the terminal before a reboot.
- `out`: where the log goes, for example `sys.stderr`. A session prints nothing by default.

Only one session can be open in a process.

The undo journal is in a temporary state directory. If an undo fails, or if
the process stops before the end, the directory stays. Then run:

```sh
ktest-api recover <state directory>
```

## The site file

A site file tells ktest-api how to reach the cluster and its nodes:

```yaml
kubeconfig: kubeconfig            # paths are relative to the site file
ssh:
  user: root
  identity: id_ed25519
  become: sudo                    # or "" for no sudo
  # strict_host_keys: true        # check the host keys (default: no check)
discover: true                    # the nodes come from the cluster
nodes:                            # entries override the discovered nodes by name
  - { name: worker-1, address: 10.0.0.11, port: 22 }
ansible:
  inventory: inventory.yaml
```

`connect(site="site.yaml")` reads the file. An unknown key is an error. A
program with its own keys in the file reads the file itself and removes its
keys. It gives the rest to `ktest_api.engine.site.parse()`, and the `Site` to
`connect(site=...)`. ktest does this.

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
ktest-api serve --site site.yaml        # http://127.0.0.1:8765/docs
make serve SITE=site.yaml               # the same, from this repository
```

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
