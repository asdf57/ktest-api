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
command in `cmd/` of ktest, and other tools are also consumers.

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
  ktest-api, never the reverse. The one exception is output: the events go to the sink that the
  consumer gives. A sink receives data. It does not raise and does not change the site.
- **Standard logging.** The log goes to the logger `ktest_api` of the `logging` module, and to its
  children. ktest-api configures no handler. The program chooses the handlers and the levels.

A test for a new feature: does a consumer that does not want this behavior have to work around it?
If yes, the feature is policy. Put it in the consumer.

## 3. Parts

```
consumer (ktest, a script, the server)
   │  Platform(...): nodes, k8s, wait, ansible
   │                                │  each call: call(engine().<method>, ...)
   ▼                                ▼
 Node, Pod, NodeGroup, K8s ...    Engine (engine/engine.py)
 net, registry, osb, shields       ├─ ssh.py      OpenSSH client, one master connection per node
 (clients for other systems)       ├─ kube.py     a small REST client for the API server
                                   ├─ ansible.py  ansible-playbook and ansible-inventory
                                   └─ proc.py     child processes and cancellation (Context)
```

- **`Platform`** (`platform.py`): `Platform(...)` reads the site (the kubeconfig, the Ansible
  inventory, the SSH key and user) and opens an `Engine`. `close()` stops the local SSH master
  processes. It changes nothing on the site. A platform that the consumer did not close closes when
  Python exits (`atexit`). This is the one automatic step, and it is local only.
- **The objects** (`_api.py`): `nodes` (`Nodes`, `NodeGroup`, `Node`),
  `k8s` (`K8s`), `wait` (`Wait`) and `ansible` (`Ansible`). A consumer can give the same objects
  under its own name (ktest: `t`).
- **The engine of each object** (`_current.py`): each object keeps the engine of its platform and
  calls `call(engine, engine.<method>, ...)`. There is no global state: a program can open more
  than one platform. `call()` converts each engine error to `KtestError` and raises `Cancelled`
  when the engine is cancelled (section 7).
- **`Engine`** (`engine/`): the work. It knows nothing about tests or consumers. It logs with the
  logging module, and it reports events to the event function that its caller gives.
- **Data** (`_json.py`): data from the site is a `Json`: a dict with typed reads along a path.
- **Network** (`net.py`): a `Node` and a `Pod` are endpoints. A probe runs in the network namespace
  of the source, with the tools of the node (`nsenter`). Thus a pod needs no tools.
- **Images** (`registry.py`): `Image(ref).file(path)` and `.extract(path, dest)` read files from a
  registry over HTTPS with the standard library. No Docker is needed.
- **Clients for other systems** (`osb.py`, `shields.py`): plain classes over the public API. The
  constructor takes the settings, and the methods take the node or the object (section 9).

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

## 6. Errors

- Each exception of ktest-api is a subclass of `KtestError`. `except KtestError` catches each
  ktest-api failure and nothing else.
- A subclass exists only when a caller must handle it in code: `CommandFailed` (`.result`),
  `WaitTimeout` (`.result`), `JSONError`, `RegistryError`, `SiteError`.
- The message tells what failed, where (the node or the object), and the cause (stderr, the API
  message). The original exception stays (`raise ... from e`).
- `Cancelled` derives from `BaseException`. `except Exception` does not catch it. It tells that the
  engine of the call is cancelled (section 7).
- A docstring tells each subclass that the function raises, and when.

## 7. Ctrl-C and cancellation

ktest-api installs no signal handler and has no interrupt API. Ctrl-C raises `KeyboardInterrupt`
in the main thread, as in any Python program. A running call stops at once:
`engine/proc.run_command` kills its child process (the whole process group) on each exception, so
the remote command also stops. Locks are `with` blocks, so they are released. Later calls work.

`NodeGroup.run` waits for its threads in short steps, so `KeyboardInterrupt` reaches the main
thread. The other threads end when their commands end.

The engine has a `Context`. A consumer that gives its own engine (`Platform(engine=...)`, ktest)
can cancel the context: each running call ends, and each call raises `Cancelled`. ktest uses this
to stop the background threads of a test.

## 8. Reboots

`node.reboot(via=<function>)` is one action:

1. The engine reads the boot ID.
2. `via()` starts the reboot. `via` is a function with no arguments. Default: `systemctl reboot`
   over SSH, under sudo.
3. The engine waits for a new boot ID, and returns the new `Boot`.

The start of a reboot is code in the consumer, not a site setting. There are no reboot classes: a
function is enough, for example `via=lambda: osb.cold_boot(node)`. `reboot()` does not ask for a confirmation, and it does not check the other nodes. A
consumer that must not have two nodes down checks this before it calls `reboot()`.

## 9. Clients and the server

- **Clients for other systems** (`net.py`, `registry.py`, `osb.py`, `shields.py`): one module for
  each system, at the top of `ktest_api`. A client is a plain class over the public API of
  `ktest_api`. Its constructor takes its settings. Its methods take the node or the object, and
  follow sections 2 and 4. ktest-api calls no code of a client. The README tells how to write one.

**Gap:** `osb.py` has placeholder paths (`/nodes/<name>`, `./ilo_reboot.sh`).

## 10. All gaps

| Area | Today | Target | Section |
|---|---|---|---|
| `osb.py` | placeholder paths | open: needs the real OSB API | 9 |
| Names | `ktest-api`, field manager and User-Agent `ktest`, `KTEST_*` variables | open: a separate decision | 1 |
