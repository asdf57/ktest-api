# Limits

Back to the [README](../README.md).

ktest-api has no guards by itself.
A caller turns guards on with `ktest_api.Limits`.
The caller selects the values.
ktest-api enforces them.

## Limits and call parameters

ktest-api has two ways to bound a call.

### Call parameters: what one call asks for

The caller gives a parameter on each call.
Examples: `pods(limit=50)`, `logs(tail=100)`, `file(path, timeout=10)`, `entries(keep=20)`.

- With no size parameter, the call returns the full result.
- ktest-api adds no hidden cap.
- A parameter is for convenience and speed.
- `raw=True` is also a call parameter. `.raw` is None unless you pass raw=True; then it holds what the source sent.

### Limits: what every call may do

The consumer gives one `Limits` object when it builds the client: `Platform(limits=Limits(...))`.

- The limits apply to each call through that client.
- A parameter cannot change them.
- `Limits()` is the default. It turns each limit off.
- Limits are for safety. Example: ktest-mcp bounds an agent with them.

### Two kinds of limit

| Kind | Fields | When a call goes over it |
|------|--------|--------------------------|
| Access rules | `read_only`, `kinds`, `allowed_file_paths`, `allowed_certificate_paths` | The call raises `Refused`. The request does not go out. |
| Size and time caps | `max_items`, `max_entries`, `max_log_bytes`, `max_file_bytes`, `max_seconds` | The call runs with the smaller value. |

`read_only` also refuses the write actions of a node.
Examples: `node.reboot()`, `node.replace_file()`, `node.cri.stop()`.
See [Read-only](#read-only).

A call that runs longer than `max_seconds` raises `WaitTimeout`.

### How a parameter and a cap combine

The call uses the smaller of the two.
A parameter can lower a cap.
A parameter can never raise a cap.

| Call | Cap | The call gets |
|------|-----|---------------|
| `pods()` | `max_items=500` | 500 |
| `pods(limit=50)` | `max_items=500` | 50 |
| `pods(limit=5000)` | `max_items=500` | 500 |
| `file(path, timeout=60)` | `max_seconds=30` | 30 s |

### A cut result

A result that a parameter or a cap can cut has the field `truncated`.
`truncated` is `True` if the source had more than the result holds.

| Call | Result | `truncated` is `True` if |
|------|--------|--------------------------|
| `k8s.list()`, `pods()`, `running_pods()`, `nodes()`, `workloads()`, `events()` | `Items` | the API has more objects |
| `node.journal.entries()`, `kernel_problems()` | `Journal` | the journal has more matches, or `keep` dropped entries |
| `k8s.logs()`, `node.cri.logs()` | `LogText` | the log is longer than the byte limit |
| `node.file()` | `FileContent` | the file is longer than `max_file_bytes` |

ktest-api finds a cut without a guess:

- An API list sends `metadata.continue` (or `remainingItemCount`) when the API has more.
- For the journal, ktest-api asks journalctl for one entry more (`-n limit+1`).
  If that entry comes, ktest-api drops it and sets `truncated`.
- For a pod log, ktest-api asks for one byte more (`limitBytes = limit + 1`).
- For a container log of crictl, ktest-api asks for one byte more (`--limit-bytes <limit + 1>`).
- For a file, ktest-api reads one byte more (`head -c <max_file_bytes + 1>`).

`Items` is a list.
A slice, a copy or `sorted()` of it is a plain list without `truncated`.

`tail` of `k8s.logs()` and `node.cri.logs()` selects lines. `truncated` does not report it.

### Where each limit is enforced

ktest-api enforces each limit at one place for each kind of request:

- the Kubernetes request: `read_only`, `kinds`, `max_items`, `max_log_bytes`, `max_seconds`;
- the node command: `max_seconds`, and `max_log_bytes` of `node.cri.logs()`;
- the path check: `allowed_file_paths`, `allowed_certificate_paths`;
- the write check, the first step of each named write action: `read_only`.

A consumer states its limits.
It does not enforce them.

### What Limits do not cover

- `node.run()` and `netns.run()` run any command.
  Limits cannot make them safe.
- A read-only consumer such as ktest-mcp never exposes them.
- Limits has no effect on Ansible.

## The fields

`Limits()` is no limit: each field is off.

`None` (or `False`, or `()`) is no limit for one field.

```python
limits = ktest_api.Limits(
    read_only=True,
    kinds=frozenset({"Pod", "Node", "Event"}),
    allowed_file_paths=("/etc/hosts", "/var/log/*", "/proc/meminfo"),
    allowed_certificate_paths=("/etc/kubernetes/pki/*.crt",),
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
| `read_only` | each named write action; each Kubernetes request | Refuses each write action of Kubernetes and of a node (see [Read-only](#read-only)). Refuses each Kubernetes request other than GET, and a GET of `exec`, `attach`, `portforward` and `proxy`. |
| `kinds` | each Kubernetes request for an object | Refuses each other kind. A pod log is of the kind `Pod`. |
| `allowed_file_paths` | `node.file()`, `node.pull()` | Reads only a path that matches a pattern (see below). |
| `allowed_certificate_paths` | `node.certificate()` | Reads only a path that matches a pattern (see below). |
| `max_file_bytes` | `node.file()` | Reads at most this many bytes. `.truncated` tells if the file is longer. |
| `max_items` | each Kubernetes list (`list`, `pods`, `nodes`, `events`, ...) | The API limit is the smaller of the `limit` of the call and `max_items`. `.truncated` tells if the API has more. |
| `max_entries` | `node.journal.entries()`, `kernel_problems()` | The journal limit is the smaller of the `limit` of `entries()` and `max_entries`. It does not change `keep`. `.truncated` tells if the journal has more. |
| `max_log_bytes` | `k8s.logs()`, `node.cri.logs()` | The byte limit is the smaller of `limit_bytes` and `max_log_bytes`. `.truncated` tells if the log is longer. For `node.cri.logs()`, the bytes include the time of each line. |
| `max_seconds` | each node command (also `node.run()`), each Kubernetes request | The timeout is the smaller of the timeout of the call and `max_seconds`. |

The constructor checks the values:

- Each pattern of `allowed_file_paths` and `allowed_certificate_paths` must start with `/`.
- Each `max_` value must be 1 or more (`max_seconds`: more than 0).
- A wrong value raises `InvalidValue`.

## Which client

`Kubernetes(limits=...)` enforces `read_only`, `kinds`, `max_items`, `max_log_bytes` and `max_seconds`.

`Nodes(limits=...)` enforces `read_only`, `allowed_file_paths`, `allowed_certificate_paths`, `max_file_bytes`, `max_entries` and `max_seconds`.

`Platform(limits=...)` gives the limits to both.

`Platform` lists the nodes of the API at its start.
Thus with `kinds`, a `Platform` needs the kind `Node`.
Without it, `Platform()` raises `Refused`.

## A refused call

A refused call raises `Refused`.
The refused request does not go out.

A value of the caller over a limit is not an error.
ktest-api uses the limit.

## Read-only

With `read_only`, each named write action raises `Refused` as its first step.
It reads nothing, runs nothing and sends nothing.

The message has the form `<where>: <method>: the limits refuse it (read_only)`.
`<where>` is the node or the object.
Example: `beelink: reboot(): the limits refuse it (read_only)`.

These actions are refused:

| Object | Actions |
|--------|---------|
| `k8s` | `apply()`, `namespace()`, `label()`, `annotate()`, `patch()`, `delete()`, `scale()`, `rollout_restart()`, `cordon()`, `uncordon()` |
| `node` | `reboot()`, `replace_file()`, `restore_file()` |
| `node.cri` | `stop()`, `remove()`, `stop_sandbox()`, `remove_sandbox()`, `exec()`, `pull()` |
| `Osb` | `cold_boot(node)`: the `read_only` of the node applies |

The Kubernetes client also checks each request.
It refuses each method other than GET.
It refuses a GET of the subresources `exec`, `attach`, `portforward` and `proxy`.
This message has the form `<method> <path>: the limits refuse it (read_only)`.

These calls are not covered:

- `node.run()` and `netns.run()` run any command.
  `read_only` cannot make them safe.
- `Ansible.play()`: Limits has no effect on Ansible.

The questions and the waits work with `read_only`.

## File paths

An entry of `allowed_file_paths` is an fnmatch glob pattern.
In a pattern, `*` also matches `/`.
The match is case-sensitive.
`None` is no file limit.
`()` allows no file.

With `allowed_file_paths`, `node.file()` does these steps:

1. The path must be absolute and normalized: no `.`, `..`, `//` or `/` at the end.
2. The path must match a pattern.
3. `realpath -e -- <path>` resolves the path on the node.
4. The real path must also match a pattern. Thus a symlink cannot lead to a path that the limits refuse.

If the path does not exist, `node.file()` returns `None`.

`node.pull(remote, local)` copies the files of a directory.
With `allowed_file_paths`, it does these steps:

1. It does steps 1 to 4 for `remote`.
2. tar copies the real path of `remote`.
3. Each regular file in the archive must match a pattern.
4. If a file does not match, `pull()` raises `Refused` and writes no local file.

Example: `/var/log/pods*` allows `node.pull("/var/log/pods", ...)`.
`/var/log/pods/*` does not allow it: `/var/log/pods` does not match.

`max_file_bytes` does not apply to `node.pull()`.

## Certificate paths

An entry of `allowed_certificate_paths` is a pattern as in `allowed_file_paths`.
`None` is no certificate limit.
`()` allows no certificate.

With `allowed_certificate_paths`, `node.certificate()` does steps 1 to 4 of `node.file()`.
openssl runs only after these steps.
realpath runs under sudo, as openssl.
With `sudo=False`, both run as the SSH user.

If the path does not exist, `node.certificate()` returns `None`.

Why two fields:

- `node.certificate()` runs `openssl x509 -noout`.
  It gives only the subject, the issuer and the dates.
- `node.file()` gives the content of the file.
- A certificate file can also hold a private key.
  Example: `/var/lib/kubelet/pki/kubelet-client-current.pem`.
- Thus a path can be in `allowed_certificate_paths` and never in `allowed_file_paths`.

A symlink needs a pattern for its real path too.
Example: `kubelet-client-current.pem` is a symlink to `kubelet-client-<date>.pem`.
`/var/lib/kubelet/pki/kubelet-client-*.pem` allows both.

## Sizes and time

With `max_file_bytes`, the read is `timeout -k 2 <timeout> head -c <max_file_bytes + 1> -- <path>`.

- `<timeout>` is the `timeout` of `node.file()`, at most `max_seconds`.
- `-k 2` is the time between SIGTERM and SIGKILL on the node.
- Thus the node ends a read that blocks, for example a FIFO.

`max_seconds` caps the local timeout of the other node commands.
ktest-api does not wrap them in `timeout` on the node.
When the local timeout ends, ktest-api kills the local ssh client.
The readers of the output stop at most 2 s later, also if the SSH master holds the pipe open.

## The line between ktest-api and a consumer

- ktest-api guards the Kubernetes requests, the write actions, the file reads, the sizes and the time.
- The consumer decides which methods its users can call.

On a node, only `max_seconds` applies to the other methods (for example `node.has_file()`).
Each of them runs a fixed command.

`python demos/limits.py` shows a client with limits.
