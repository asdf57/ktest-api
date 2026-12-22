# Limits

Back to the [README](../README.md).

ktest-api has no guards by itself.
A caller turns guards on with `ktest_api.Limits`.
The caller selects the values.
ktest-api enforces them.

By default nothing is limited.
`Limits()` turns each field off.
A call has a fixed timeout or its own `timeout=` parameter.

## Limits and call parameters

ktest-api has two ways to bound a call.

### Call parameters: what one call asks for

The caller gives a parameter on each call.
Examples: `pods(limit=50)`, `logs(tail=100)`, `file(path, max_bytes=4096)`, `entries(tail=20)`.

- With no size parameter, the call returns the full result.
- ktest-api adds no hidden cap.
- A size parameter is for convenience and speed.
- `raw=True` is also a call parameter. See [the raw flag](objects.md#the-raw-flag).

### The size parameters

Each name has one meaning.

| Name | Meaning | Calls |
|------|---------|-------|
| `limit` | the first N items that the source sends | `k8s.list()`, `pods()`, `running_pods()`, `nodes()`, `events()`, `workloads()`, `Concourse.builds()` |
| `tail` | the last (newest) N lines or entries | `k8s.logs()`, `node.cri.logs()`, `k8s.log_lines()`, `node.cri.log_lines()`, `node.journal.entries()`, `kernel_problems()`, `Concourse.build_log_tail()` |
| `max_bytes` | at most N bytes | `k8s.logs()`, `node.cri.logs()`, `k8s.log_lines()`, `node.cri.log_lines()`, `node.file()`, `Concourse.build_log_lines()` |

One exception:

- `Ansible.play(limit=)` is the host pattern of Ansible (`-l`).
- It keeps the term of Ansible. It does not count items.

`max_bytes` is an exact byte cut, with one exception:

- `Concourse.build_log_lines(max_bytes=n)` stops after the line that reaches `n` bytes.
- The last line is complete.
- Thus the lines can have some bytes more than `n`.

`max_bytes` of a text log counts only the text of the log:

- `k8s.logs()` and `node.cri.logs()` count the same bytes.
- The limit of crictl (`--limit-bytes`) counts the times of the lines too.
  Thus `node.cri.logs()` reads the current log file (the kubelet rotates it) and cuts the text itself.
- `k8s.log_lines()` and `node.cri.log_lines()` count the bytes with the time of each line.

### Limits: what each call can do

The consumer gives one `Limits` object when it builds the client: `Platform(limits=Limits(...))`.

- The limits apply to each call through that client.
- A parameter cannot change them.
- `Limits()` is the default. It turns each limit off.
- Limits are for safety. Example: ktest-mcp bounds an agent with them.

### Two kinds of limit

| Kind | Fields | When a call goes over it |
|------|--------|--------------------------|
| Access rules | `read_only`, `kinds`, `allowed_file_paths`, `allowed_certificate_paths` | The call raises `Refused`. The request does not go out. |
| Time cap | `max_seconds` | The call runs with the smaller timeout. |

Limits has no size cap.
Thus Limits cuts no list, no log and no file.
A consumer that needs a size bound gives the size parameter on each call.

The rule of `read_only`: no named call of ktest-api changes the site.
`read_only` and the path limits do not cover `node.run()` and `netns.run()`.
Only `max_seconds` applies to them.
See [Read-only](#read-only).

A call that runs longer than `max_seconds` raises `WaitTimeout`.

`max_seconds` covers only the node commands and the Kubernetes requests.
It does not cover Concourse, Osb, Registry, Deb or Ansible.

### How a timeout and the cap combine

The call uses the smaller of the two.
A parameter can lower the cap.
A parameter can never raise the cap.

| Call | Cap | The call gets |
|------|-----|---------------|
| `file(path, timeout=10)` | `max_seconds=30` | 10 s |
| `file(path, timeout=60)` | `max_seconds=30` | 30 s |

### A cut result

The rule: `truncated` is `True` when `limit` or `max_bytes` cut the result.
`tail` selects data and never sets it.

Why:

- `limit` is about the completeness of a list.
  A caller judges the whole list, for example "each pod runs".
  A silent cut gives a wrong answer, so the result must tell it.
- `max_bytes` is the same for a text: the text is not complete.
- `tail` is about recency.
  The caller asks for the newest data, so older data is expected.

| Call | Result | `truncated` is `True` if |
|------|--------|--------------------------|
| `k8s.list()`, `pods()`, `running_pods()`, `nodes()`, `workloads()`, `events()` | `Items` | `limit` cut the list: the API has more objects |
| `k8s.logs()`, `node.cri.logs()` | `LogText` | the text of the log is longer than `max_bytes` (the bytes do not include the times of crictl) |
| `k8s.log_lines()`, `node.cri.log_lines()` | `Items[LogLine]` | the log is longer than `max_bytes` (the bytes include the time of each line) |
| `node.file()` | `FileContent` | the file is longer than `max_bytes` |
| `Concourse.builds()` | `Items` | `limit` cut the list: the job has more builds |
| `Concourse.build_log_lines()` | `LogLines` | the log is longer than `max_bytes` |

`node.journal.entries()` and `kernel_problems()` give a `Journal`.
It has no `truncated`: its size parameter is `tail`.

ktest-api finds a cut as follows:

- An API list sends `metadata.continue` (or `remainingItemCount`) when the API has more.
- For a pod log, ktest-api asks for one byte more (`limitBytes = max_bytes + 1`).
- For a container log of crictl, ktest-api asks for one byte more (`--limit-bytes <max_bytes + 1>`).
- For a file, ktest-api reads one byte more (`head -c <max_bytes + 1>`).
- For a Concourse log, ktest-api stops after the line that goes over `max_bytes`.
- For `Concourse.builds()`, ktest-api asks for one build more (`?limit=<limit + 1>`).

Thus a source of exactly `limit` items or `max_bytes` bytes gives `truncated=False`.
One item or one byte more gives `True`.

`Items` is a list.
A slice, a copy or `sorted()` of it is a plain list without `truncated`.

`tail` of `k8s.logs()` and `node.cri.logs()` selects lines. `truncated` does not report it.
`max_bytes` counts from the start of the lines that `tail` selects.

### Where each limit is enforced

ktest-api enforces each limit at one place for each kind of request:

- the Kubernetes request: `read_only`, `kinds`, `max_seconds`;
- the node command: `max_seconds`;
- the path check: `allowed_file_paths`, `allowed_certificate_paths`;
- the write check, the first step of each named write action: `read_only`.

A consumer states its limits.
It does not enforce them.

### What Limits do not cover

- `node.run()` and `netns.run()` run any command.
  Limits cannot make them safe.
- A read-only consumer such as ktest-mcp never exposes them.

## The fields

`Limits()` is no limit: each field is off.

`None` (or `False` for `read_only`) is no limit for one field.
An empty value is a limit: `()` allows no path, and an empty set of kinds allows no kind.

```python
limits = ktest_api.Limits(
    read_only=True,
    kinds=frozenset({"Pod", "Node", "Event"}),
    allowed_file_paths=("/etc/hosts", "/var/log/*", "/proc/meminfo"),
    allowed_certificate_paths=("/etc/kubernetes/pki/*.crt",),
    max_seconds=30,
)
api = ktest_api.Platform(limits=limits)
```

| Field | Where | Effect |
|-------|-------|--------|
| `read_only` | each named write action; each Kubernetes request | Refuses each named write action, and each Kubernetes request other than a read. See [Read-only](#read-only). |
| `kinds` | each Kubernetes request for an object | Refuses each other kind. A pod log is of the kind `Pod`. |
| `allowed_file_paths` | `node.file()`, `node.has_file()`, `node.real_path()`, `node.pull()`, `node.sysctl()`, `node.set_sysctl()`, `node.cni_configs()`, `node.conntrack()`, `node.systemd.boot_timeline(files=)`, `node.dpkg.package_of()` | Reads only a path that matches a pattern (see below). |
| `allowed_certificate_paths` | `node.certificate()` | Reads only a path that matches a pattern (see below). |
| `max_seconds` | each node command (also `node.run()`), each Kubernetes request | The timeout is the smaller of the timeout of the call and `max_seconds`. The node ends a node command at that time (`timeout`). |

The constructor checks the values:

- `read_only` must be a bool.
- `kinds`, `allowed_file_paths` and `allowed_certificate_paths` must be `None`, or a list, a tuple, a set or a
  frozenset of str.
  A str is not a collection here: `kinds="Pod"` raises `TypeError`.
- Limits keeps `kinds` as a frozenset and each path field as a tuple.
- Each pattern of `allowed_file_paths` and `allowed_certificate_paths` must start with `/`.
- `max_seconds` must be `None` or a number, and more than 0.
- A wrong type raises `TypeError`.
  A wrong value raises `InvalidValue`.

## Which client

`Kubernetes(limits=...)` enforces `read_only`, `kinds` and `max_seconds`.

`Nodes(limits=...)` enforces `read_only`, `allowed_file_paths`, `allowed_certificate_paths` and `max_seconds`.

`Ansible(limits=...)` enforces `read_only`.

`Platform(limits=...)` gives the limits to all three.

`Platform` lists the nodes of the API at its start.
Thus with `kinds`, a `Platform` needs the kind `Node`.
Without it, `Platform()` raises `Refused`.

## A refused call

A refused call raises `Refused`.
The refused request does not go out.

A timeout of the caller over `max_seconds` is not an error.
ktest-api uses `max_seconds`.

## Read-only

The rule: no named call of ktest-api changes the site.
`read_only` does not cover `node.run()` and `netns.run()`.

With `read_only`, each named write action raises `Refused` as its first step.
The refusal comes before the checks of the arguments.
Thus a write with a bad argument also raises `Refused`, not `InvalidValue` or `TypeError`.
It reads nothing, runs nothing and sends nothing.

The message has the form `<where>: <method>: the limits refuse it (read_only)`.
`<where>` is the node or the object.
Example: `beelink: reboot(): the limits refuse it (read_only)`.

These actions are refused:

| Object | Actions |
|--------|---------|
| `k8s` | `apply()` (`<where>` is the URL of the API server), `create_namespace()`, `set_labels()`, `set_annotations()`, `patch()`, `delete()`, `scale()`, `rollout_restart()`, `cordon()`, `uncordon()` |
| `node` | `reboot()`, `replace_file()`, `restore_file()`, `set_sysctl()`, `load_module()`, `unload_module()` |
| `node.systemd` | `restart()` |
| `Device` | `create_vfs()`, `remove_vfs()`, `set_vf()` |
| `netns` | `add_vlan()`, `add_address()`, `set_link()`, `add_route()`, `move_link()`, `rename_link()`, `delete_link()`, `set_mtu()` (`<where>` is the label of the namespace: the node, the pod, or `<node>/pid:<pid>`) |
| `Interface` | `set_feature()`, `set_rings()`, `set_channels()` (`<where>` is the node or the pod) |
| `node.cri` | `stop()`, `remove()`, `stop_sandbox()`, `remove_sandbox()`, `exec()`, `pull()` |
| `Osb` | `cold_boot(node)`: the `read_only` of the node applies. The one check before the refusal: the node must be a `Node`, because the limits are on the node. |
| `Ansible` | `play()`: the message has the form `ansible <play>: play(): the limits refuse it (read_only)` |

The Kubernetes client also checks each request.
It refuses each method other than GET.
It refuses a GET of the subresources `exec`, `attach`, `portforward` and `proxy`.
It allows two proxy requests of a node:

- `GET /api/v1/nodes/<node>/proxy/stats/summary` of `k8s.usage()`;
- `GET /api/v1/nodes/<node>/proxy/configz` of `k8s.kubelet_config()`.

The kubelet only reads for them.
This message has the form `<method> <path>: the limits refuse it (read_only)`.

These calls are not covered:

- `node.run()` and `netns.run()` run any command.
  `read_only` cannot make them safe.

These calls still work with `read_only`. They change no state of the site:

- `probe(...).run()`: it sends test packets. It runs ping, ip and tcpdump under sudo.
- `node.pull()`: it reads the node and writes local files only.
- `Package.extract()` and `Image.extract()`: they read a package or a registry and write local files only.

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
5. cat or head reads the real path. Thus a change of a symlink after step 3 has no effect.

A relative path, or a path with a NUL character, raises `InvalidValue` before the check.
If the path does not exist, `node.file()` returns `None`.

These methods do the same steps for each path that the caller gives:

- `node.has_file(path)`: stat runs on the real path. A path that does not exist gives `False`.
- `node.real_path(path)`: the real path must also match. Else the call raises `Refused`.
- `node.systemd.boot_timeline(files=...)`: stat reads the real path of each file.

Two methods check the text of the path only:

- `node.dpkg.package_of(path)`: dpkg reads its database, not the file. Thus the path is not resolved.
- `node.conntrack()`: its three files (`/proc/sys/net/netfilter/nf_conntrack_count`,
  `/proc/sys/net/netfilter/nf_conntrack_max` and `/proc/net/stat/nf_conntrack`) must each match a pattern.

`node.sysctl(names)` also obeys `allowed_file_paths`:

- The file of each name under `/proc/sys` must match a pattern.
- Example: `net.ipv4.ip_forward` is `/proc/sys/net/ipv4/ip_forward`.
- The check uses the text of the path only: `/proc/sys` has no symlinks.
- If a name does not match, `sysctl()` raises `Refused` and runs nothing.

`node.set_sysctl(name, value)` reads the old value with `sysctl()` before it writes.
Thus the same check applies to it:

- The file of the name must match a pattern of `allowed_file_paths`.
- If it does not match, `set_sysctl()` raises `Refused`. It reads nothing and writes nothing.
- `read_only` refuses `set_sysctl()` first.

`node.cni_configs()` reads each file of `/etc/cni/net.d` with `node.file()`:

- Steps 1 to 5 of `node.file()` apply to each file.
- If the limits refuse a file, `cni_configs()` raises `Refused`.
- `find` lists the names in the directory before the reads. The list has no check: it has no content.

`node.pull(remote, local)` copies the files of a directory.
With `allowed_file_paths`, it does these steps:

1. It does steps 1 to 4 for `remote`.
2. tar copies the real path of `remote`.
3. Each regular file in the archive must match a pattern.
4. If a file does not match, `pull()` raises `Refused` and writes no local file.

Example: `/var/log/pods*` allows `node.pull("/var/log/pods", ...)`.
`/var/log/pods/*` does not allow it: `/var/log/pods` does not match.

## Certificate paths

An entry of `allowed_certificate_paths` is a pattern as in `allowed_file_paths`.
`None` is no certificate limit.
`()` allows no certificate.

With `allowed_certificate_paths`, `node.certificate()` does steps 1 to 4 of `node.file()`.
openssl runs only after these steps.
openssl reads the real path. Thus a change of a symlink after step 3 has no effect.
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

## Time

With `max_seconds`, the node also ends each node command.
ktest-api puts `timeout -k 2 <seconds>` before the command:

- `<seconds>` is the timeout of the call, at most `max_seconds`, with three decimals.
- `timeout` comes before `sudo`. Thus the argv of sudo stays exact for a sudoers rule.
- Example: `env ... timeout -k 2 30.000 sudo -n -- iptables-save -t nat`.
- `timeout` sends SIGTERM. sudo sends it on to its command.
- After 2 s, `timeout` sends SIGKILL to sudo.
- sudo cannot send SIGKILL on. A command under sudo that ignores SIGTERM continues.
- The local timeout is 5 s later. Thus the node ends the command first.
- When the node ends the command, the call raises `WaitTimeout`.
  ktest-api knows it from the exit code (124, 137, or 255 from ssh) and the duration.

Without `max_seconds`, the node does not end a command.
When the local timeout ends, ktest-api kills the local ssh client.
The command can continue on the node.
The readers of the output stop at most 2 s later, also if the SSH master holds the pipe open.

`node.file()` always uses `timeout` on the node, also without `max_seconds`:

- Without `max_bytes`: `timeout -k 2 <timeout> cat -- <path>`.
- With `max_bytes`: `timeout -k 2 <timeout> head -c <max_bytes + 1> -- <path>`.
- With `sudo=True`, `sudo -n --` comes after `timeout`.
- `<timeout>` is the `timeout` of `node.file()`, at most `max_seconds`.
- Thus the node ends a read that blocks, for example a FIFO.

## The line between ktest-api and a consumer

- ktest-api guards the Kubernetes requests, the write actions, the file reads and the time.
- The consumer decides which methods its users can call, and the size parameter of each call.

On a node, only `max_seconds` applies to the other methods.
Each of them reads fixed files or runs a fixed command with no path of the caller.
Examples: `node.facts()`, `node.kernel_cmdline()`, `node.kernel_modules()` and `node.boot_id()`.

`python demos/limits.py` shows a client with limits.
