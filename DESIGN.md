# ktest-api design

This file is for changes to ktest-api. README.md is the user guide. Write all documents, comments
and commit messages in Simplified Technical English: short sentences, active voice, present tense,
one instruction in each sentence.

This file describes the target design. Where the code is different today, a **Gap** note tells the
difference. When the code agrees, remove the note. Section 10 lists all gaps.

## 1. Purpose

ktest-api is a Python library for actions on a Kubernetes site: the cluster (the API server), the
nodes (SSH), Ansible plays, container registries, and products on the site (extensions such as
OSB and Shields).

ktest-api is not only for ktest. ktest, the test platform, is one consumer. A script, a notebook, a
command in `cmd/` of ktest, the HTTP server, and other tools are also consumers.

## 2. Principle: a mechanism with no opinions

ktest-api follows the style of Go: no hidden control flow, simple constructs, and code that states
its intent. Little happens behind the scenes. ktest-api gives mechanisms. Each consumer decides its
policy.

- **Do exactly what the caller asks.** The object that the caller gives is the object that goes to
  the API server. The command that the caller gives is the command that runs.
- **No hidden control flow.** A call does what its name tells, and nothing more. ktest-api runs no
  code that the caller did not call. Cancellation comes only from a call, at a line that the caller
  can see.
- **No automatic cleanup.** ktest-api records no changes and undoes nothing by itself. A change
  returns a `Handle`, and the caller decides if and when it calls `handle.undo()`.
- **No added data.** ktest-api adds no labels, annotations or names of a consumer to the objects
  of the caller. A consumer that wants its own data adds it.
- **No consumer policy.** Guards, confirmations, health checks and retries are policy. ktest-api
  has none. A consumer that wants one writes it as code before its call. Example: a consumer that
  must not have two nodes down checks the other nodes before it calls `node.reboot()`.
- **No callbacks.** ktest-api calls no code of the consumer at its own events. The consumer calls
  ktest-api, never the reverse. The one exception is output: the log lines and the events go to
  the sinks that the consumer gives. A sink receives data. It does not raise and does not change
  the site.
- **Silent by default.** A session prints nothing. The log and the events go to the functions that
  the consumer gives.

A test for a new feature: does a consumer that does not want this behavior have to work around it?
If yes, the feature is policy. Put it in the consumer.

## 3. Parts

```
consumer (ktest, a script, the server)
   │  connect(...) ─► Session ─► Platform: nodes, k8s, wait, ansible
   │                                │  each call: call(engine().<method>, ...)
   ▼                                ▼
 Node, Pod, NodeGroup, K8s ...    Engine (engine/engine.py)
 net (probes), registry (images)   ├─ ssh.py      OpenSSH client, one master connection per node
 ext/ (products)                   ├─ kube.py     a small REST client for the API server
                                   ├─ ansible.py  ansible-playbook and ansible-inventory
                                   └─ proc.py     child processes and cancellation (Context)
```

- **`connect()` and `Session`** (`session.py`): `connect()` reads the site (the kubeconfig, the
  Ansible inventory, the SSH key and user), opens an `Engine`, and returns a `Session`. A `Session`
  is a `Platform`. `close()` stops the local SSH master processes. It changes nothing on the site.
  A session that the consumer did not close closes when Python exits (`atexit`). This is the one
  automatic step, and it is local only.
- **`Platform`** (`_api.py`): the objects of a site. `nodes` (`Nodes`, `NodeGroup`, `Node`),
  `k8s` (`K8s`), `wait` (`Wait`) and `ansible` (`Ansible`). A consumer can give the same objects
  under its own name (ktest: `t`).
- **The current engine** (`_current.py`): the objects call `call(engine().<method>, ...)`. The
  engine of the process is set with `attach()`. `call()` converts each engine error to
  `KtestError` and raises `Cancelled` when the engine is stopped (section 7).
- **`Engine`** (`engine/`): the work. It knows nothing about tests or consumers. It reports through
  the log and event functions that its caller gives.
- **Data** (`_json.py`): data from the site is a `Json`: a dict with typed reads along a path.
- **Network** (`net.py`): a `Node` and a `Pod` are endpoints. A probe runs in the network namespace
  of the source, with the tools of the node (`nsenter`). Thus a pod needs no tools.
- **Images** (`registry.py`): `Image(ref).file(path)` and `.extract(path, dest)` read files from a
  registry over HTTPS with the standard library. No Docker is needed.
- **Extensions** (`ext/`): node extensions and cluster extensions for products. See
  `src/ktest_api/ext/README.md`.
- **HTTP server** (`server.py`, the extra `ktest-api[server]`): a consumer. It gives a session
  over HTTP, one session at a time.
- **CLI** (`cli.py`): `ktest-api serve`.

## 4. Calls

Each public function or method is a question or an action. Its name tells which.

- **A question** reads the state and changes nothing: `file()`, `has_file()`, `pods()`,
  `reachable()`. "No" and "not there" are answers (`False`, `None`), not exceptions. A measurement
  is a question: it returns the data, also when the data shows a failure.
- **An action** changes something or waits for something: `apply()`, `reboot()`,
  `wait.node_ready()`. If it cannot do its work, it raises. If it returns a value, the value is the
  result of the work (a `Boot`, a `Handle`), not a status. A form that does not raise
  (`check=False`, `on_timeout="return"`) exists only where many callers expect the failure.
- **An expectation** (`expect_*`) judges data and returns an `Expectation` (name, ok, node,
  evidence). It records nothing. The consumer decides what to do with it.
- **Commands run as the SSH user.** `node.run(cmd)` runs `cmd` as it is. `node.run(cmd, sudo=True)`
  runs it under sudo. ktest-api adds no sudo to a command of the caller. A method that needs root
  for its own work (`node.journal()`, a probe with `nsenter`, `node.replace_file()`) uses sudo,
  and its docstring tells this.
- **Durations** are seconds or strings ("10m"). Each remote call and each wait has a timeout.
- **Wrappers** exist only for core operations (`k8s.namespace`, `k8s.label`, `node.cordon`). The
  general call (`k8s.apply` with a full manifest, `node.run`) always works.

**Gap:** today `node.run()` and the other node calls use sudo by default, except for the user
root. `connect()` sets `ssh.become: sudo`. The parameter `sudo=False` turns it off for one call.

## 5. Changes and undo

An action that changes the site returns a `Handle`. Just before the change, the action reads the
old state. The handle keeps the old state in memory. `handle.undo()` restores it. Nothing calls
`undo()` unless the caller calls it.

| Action | The handle keeps | `undo()` |
|---|---|---|
| `k8s.apply(m)` | for each object: its old manifest, or "did not exist" | applies the old manifest again, or deletes the object |
| `k8s.namespace(n)` | whether the namespace existed | deletes the namespace only if the call made it |
| `k8s.label`, `k8s.annotate`, `k8s.patch` (merge) | the old value of each changed key | sets the old values again |
| `k8s.scale` | the old replica count | scales back |
| `node.cordon()` | the old value of `spec.unschedulable` | sets the old value again |
| `node.replace_file()` | the original file, kept on the node | moves the original back |
| `node.run(cmd)` | no handle: a command has no known inverse | - |

- An undo restores the old state. Thus an undo never deletes an object that existed before the
  change.
- The handle is in memory. If the process stops, the handle is lost. A consumer that must clean up
  after a crash writes a cleanup that finds the state itself. These actions make that possible:
  - `k8s.delete` does not fail if the object does not exist.
  - `node.uncordon()` sets `unschedulable` to false, also if it is false.
  - `node.restore_file(path)` moves the original back if it exists, and does nothing if not.

**Gap:** today each change writes an undo entry to a journal on disk (`engine/journal.py`,
`undo.jsonl`), the parameter `undo=True` is the default, `Session.close()` runs the journal, and
`ktest-api recover` runs the entries that are left. `Handle.undo()` runs the journal entry, a fixed
inverse ("delete what apply made"), not the old state. `Handle.release()` removes an entry.
`node.cordon()` returns no handle. `k8s.apply` adds the label `ktest.io/run` and refuses to
change an object without that label (`GuardRefused`). `node.restore_file` does not exist.
`k8s.delete` is already idempotent.

## 6. Errors

- Each exception of ktest-api is a subclass of `KtestError`. `except KtestError` catches each
  ktest-api failure and nothing else.
- A subclass exists only when a caller must handle it in code: `CommandFailed` (`.result`),
  `WaitTimeout` (`.result`), `JSONError`, `RegistryError`, `SiteError`.
- The message tells what failed, where (the node or the object), and the cause (stderr, the API
  message). The original exception stays (`raise ... from e`).
- `Cancelled` derives from `BaseException`. `except Exception` does not catch it. It tells that the
  consumer stopped the session (section 7).
- A docstring tells each subclass that the function raises, and when.

**Gap:** `GuardRefused` exists for the reboot guards and the apply guard. Both guards go (sections
5 and 8), and `GuardRefused` goes with them.

## 7. Cancellation

The engine has a `Context`. A consumer stops the calls through the session, at two levels:

- **`interrupt()`**: a call that runs now runs to completion, or to its own timeout. Then it raises
  `Cancelled` one time. If no call runs, the next call raises it. Later calls work again. Thus the
  consumer's `finally` blocks can still call ktest-api. Use it for a graceful stop.
- **`cancel()`**: a call that runs now ends at once. The engine kills its remote command (the whole
  process group) and ends its wait. The engine (locks, connections, threads) stays consistent. The
  call raises `Cancelled`, and each later call raises `Cancelled` at once. Use it for a fast stop.

ktest-api installs no signal handler. A consumer that handles SIGINT calls `interrupt()` or
`cancel()`.

**In a call:** ktest-api marks the time in which a thread runs an engine call or `NodeGroup.run`.
A consumer reads the mark (`in_call()`). A consumer that raises an exception from a signal handler
must not raise it while the mark is set: an exception there can leave a lock held. Example: ktest
calls `interrupt()`, and raises `Cancelled` itself only if `in_call()` is false (ktest DESIGN.md,
section 9).

`NodeGroup.run` waits for its threads with a loop that checks the context. After `interrupt()`,
each thread finishes its current call. Then `NodeGroup.run` raises `Cancelled` one time.

**Gap:** today the engine has one level: `ctx.cancel()` ends the running calls at once. There is
no `interrupt()`, no `in_call()`, and `NodeGroup.run` waits with `concurrent.futures.wait`, which a
signal can interrupt while it holds the locks of the futures.

## 8. Reboots

`node.reboot(via=<RebootMethod>)` is one action:

1. The engine reads the boot ID.
2. The reboot method starts the reboot (default: `Ssh`, `systemctl reboot` over SSH).
3. The engine waits for a new boot ID, and returns the new `Boot`.

The reboot method is code (`RebootMethod` subclasses in `reboot.py`, or in the consumer), not a
site setting. `reboot()` does not ask for a confirmation, and it does not check the other nodes. A
consumer that must not have two nodes down checks this before it calls `reboot()`.

**Gap:** today the engine refuses a reboot while another node is down (`reboot_begin`), and
`wait.node_ready` clears that state. `connect()` asks on the terminal before the first reboot of
each node (`ask_on_terminal`), unless `Config.yes`. `reboot()` calls the `before_reboot` and
`after_reboot` methods of each `Hooks` object in `platform.hooks`. The `Node.reboot` docstring
names the observations of ktest. The stubs `IpmiPowerCycle` and `IloColdBoot` raise
`NotImplementedError`.

## 9. Extensions and the server

- **Extensions** (`ext/`): one module for each product or system. A node extension wraps a node,
  and a cluster extension wraps the platform. An extension uses only the public API of
  `ktest_api`, and follows sections 2 and 4. See `src/ktest_api/ext/README.md`.
- **The HTTP server** is a consumer of the session. It maps the calls to HTTP. It adds no policy.
  `DELETE /session` closes the session.

**Gap:** today `Hooks` and `platform.hooks` exist. Their only user is the node samplers of ktest
(`t.observe`): before a reboot, a hook pulls the sampler data from `/run` (a tmpfs) and enables a
boot unit; after the reboot, a hook adopts that unit. ktest must change first: the observer enables
the boot unit when the observation starts, and writes to a directory on disk, one subdirectory for
each boot ID. Then `Hooks` goes.

**Gap:** today `DELETE /session` undoes the changes before it closes the session, and the request
bodies have `undo` fields. `ext/osb.py` reads `KTEST_OSB_*` variables and has placeholder paths.

## 10. All gaps

| Area | Today | Target | Section |
|---|---|---|---|
| Undo | a journal on disk, `undo=True` by default, the undo at `close()`, `ktest-api recover` | a `Handle` with the old state in memory; the caller calls `undo()` | 5 |
| `Handle` | runs a journal entry, a fixed inverse; `release()` | restores the old state; no `release()` | 5 |
| Labels | `k8s.apply` adds `ktest.io/run` | nothing added | 2, 5 |
| Apply guard | `GuardRefused` for an object without the run label | no guard | 5 |
| `restore_file` | does not exist | `node.restore_file(path)`, idempotent | 5 |
| `cordon()` | no handle | returns a `Handle` | 5 |
| Cancellation | one level, `cancel()` | `interrupt()` and `cancel()`, `in_call()` | 7 |
| `NodeGroup.run` | `concurrent.futures.wait` | a loop that checks the context | 7 |
| Reboot guards | in the engine; confirmation on the terminal; `Config.yes` | none; a consumer checks before its call | 2, 8 |
| `Hooks` | `before_reboot`, `after_reboot`, used only by the ktest observer | removed, after the observer changes | 2, 9 |
| `GuardRefused` | used by both guards | removed | 6 |
| Reboot stubs | `IpmiPowerCycle`, `IloColdBoot` | removed | 8 |
| Server | `DELETE /session` undoes; `undo` fields | closes only | 9 |
| sudo | node calls use sudo by default (`become: sudo`), except as root | no sudo unless `sudo=True` | 4 |
| Names | `ktest-api`, field manager and User-Agent `ktest`, `KTEST_*` variables | open: a separate decision | 1 |
