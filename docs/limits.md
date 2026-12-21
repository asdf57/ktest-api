# Limits

Back to the [README](../README.md).

ktest-api has no guards by itself.
A caller turns guards on with `ktest_api.Limits`.
The caller selects the values.
ktest-api enforces them.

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
| `max_log_bytes` | `k8s.logs()` | The byte limit is the smaller of `limit_bytes` and `max_log_bytes`. `.truncated` tells if the log is longer. |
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

## What Limits does not do

Limits does not make `node.run()` or `netns.run()` safe.
ktest-api cannot judge an arbitrary command.
A consumer that must be safe never gives `node.run()` or `netns.run()` to its users.

This is the line between ktest-api and a consumer such as ktest-mcp:

- ktest-api guards the Kubernetes requests, the file reads, the sizes and the time.
- The consumer decides which methods its users can call.

Limits has no effect on Ansible.

On a node, only `max_seconds` applies to the other methods (for example `node.has_file()`).
Each of them runs a fixed command.

`python demos/limits.py` shows a client with limits.
