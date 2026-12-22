# ktest-api design

This file is for changes to ktest-api.
README.md and `docs/` are the user guide.

Write all documents, comments and commit messages in Simplified Technical English:

- short sentences;
- active voice;
- present tense;
- one instruction in each sentence;
- one idea on each line.

This file describes the target design.
Where the code is different today, a **Gap** note tells the difference.
When the code agrees, remove the note.
Section 10 lists all gaps.

## 1. Purpose

ktest-api is a Python library for actions on a Kubernetes site:

- the cluster (the API server);
- the nodes (SSH);
- Ansible plays;
- container registries and apt repositories;
- products on the site and other systems (OSB, Concourse).

ktest-api is not only for ktest.
ktest, the test platform, is one consumer.
A script, a notebook, a command in `cmd/` of ktest, ktest-mcp and other tools are also consumers.

## 2. Principle: a mechanism with no opinions

ktest-api follows the style of Go: no hidden control flow, simple constructs, and code that states
its intent.
Little happens behind the scenes.
ktest-api gives mechanisms.
Each consumer decides its policy.

**Do exactly what the caller asks.**
The object that the caller gives is the object that goes to the API server.
The command that the caller gives is the command that runs.

**No hidden control flow.**
A call does what its name tells, and nothing more.
ktest-api runs no code that the caller did not call.
A call ends at its timeout, or when Ctrl-C raises `KeyboardInterrupt`.

**No automatic cleanup.**
ktest-api records no changes and undoes nothing by itself.
A change returns a `Handle`.
The caller decides if and when it calls `handle.undo()`.

**No added data.**
ktest-api adds no labels, annotations or names of a consumer to the objects of the caller.
A consumer that wants its own data adds it.

**No consumer policy.**
Guards, confirmations, health checks and retries are policy.
ktest-api has none by itself.
A consumer that wants one writes it as code before its call.
Example: a consumer that must not have two nodes down checks the other nodes before it calls
`node.reboot()`.

**Limits are a mechanism.**

- A caller can turn on guards with `Limits`: read-only, the kinds, the file paths, the certificate paths and
  the time.
- By default nothing is limited.
- The caller selects the values.
- ktest-api enforces them at its choke points: the Kubernetes request, the kind mapping, the path
  check, the SSH command, and each named write action.
- Limits has no size cap. A size cap at a distance cuts a list that an internal step must see whole.
- A call that can return much data has its own size parameter: `limit`, `tail` or `max_bytes`.
- ktest-api never adds a guard by itself.
- Limits does not make `node.run()` or `netns.run()` safe: an arbitrary command cannot be judged.
- Only `max_seconds` applies to `node.run()` and `netns.run()`.

**No callbacks.**
ktest-api calls no code of the consumer at its own events.
The consumer calls ktest-api, never the reverse.
The one function that ktest-api calls is the one that the caller gives for that call.
Examples: `node.reboot(via=...)` and `wait.until(fn)`.

**Standard logging.**
The log goes to the logger `ktest_api` of the `logging` module, and to its children.
ktest-api configures no handler.
The program chooses the handlers and the levels.

A test for a new feature: does a consumer that does not want this behavior have to work around it?
If yes, the feature is policy.
Put it in the consumer.

## 3. Parts

```
consumer (ktest, ktest-mcp, a script)
   │
   ├─ Kubernetes(kubeconfig)          ─► _kube.py      a small REST client for the API server
   ├─ Nodes(inventory, k8s_nodes=)    ─► _ssh.py       OpenSSH; optional shared connections
   │                                     _inventory.py the inventory hosts, matched to the cluster
   ├─ Ansible(inventory)              ─► ansible.py    ansible-playbook and ansible-inventory
   ├─ Wait(kubernetes)
   └─ Platform(...): all of them for one site, linked
 Node, Pod, NodeGroup, net, device, cri, journal, systemd, kernel, registry, deb, osb, concourse
```

**The clients.**

- There is one module for each: `kubernetes.py`, `node.py`, `wait.py`, `ansible.py`.
- `result.py` has the shared types: `Result`, `Handle`, `Boot`, `Items`, `LogText`, `LogLine`, `WaitResult`.
- Each other data type is in the module of its part, for example `Pod` in `kubernetes.py`.
- `Kubernetes` holds the client of the API server.
- `Nodes` holds the SSH client and the inventory.
- Each object calls its client directly.
  There is no layer between them, and no global state.
- A program can open more than one client of each kind.

**No links between the clients.**

- `Kubernetes`, `Nodes`, `Wait` and `Ansible` hold no reference to each other.
- `Nodes(..., k8s_nodes=k8s.nodes())` takes the Kubernetes nodes as data.
  Each inventory host that matches one gets the Kubernetes name.
- A `Node` is the machine over SSH. Its Kubernetes view is `k8s.node(node)`.
- A `Pod` is data.
- `Platform` builds the four for one site.
  It alone has the calls that need two of them: `pod_netns(pod)`.

**Shared connections** (`share_connections=SharedConnectionConfig()`).

- There is one local SSH master process for each node.
- The default is off: each command opens its own SSH connection.
- `close()` stops the processes and changes nothing on the site.
- Python calls `close()` at exit (`atexit`).
  This is the one automatic step, and it is local only.

**The private modules** (`_ssh`, `_kube`, `_proc`, `_http`, `_inventory`, `_json`, `_util`, `_values`).

- `_ssh`, `_kube`, `_proc` and `_http` are the SSH, Kubernetes, process and HTTP clients.
- `_inventory` reads the inventory. `_json` reads JSON data. `_util` has small shared helpers.
- `_values` checks the values of the caller.
- They know nothing about tests or consumers.
- They log with the logging module, and they raise `ktest_api.Error` subclasses.

**Data.**

- An object that ktest-api understands is a typed class (`Pod`, `Sandbox`, `Interface`, `Unit`, ...).
- Raw data is a plain `dict`: Kubernetes objects, `.json()`, inventory vars, the `.raw` field of a
  class.
- `.raw` is `None` by default. See [the raw flag](docs/objects.md#the-raw-flag).
- Code reads raw data with `.get()`, not with `[]` chains, and checks the result.
- A parser raises `JSONError` if a value that it needs is missing (the private helpers in
  `_json.py`).

**Network** (`net.py`, `device.py`).

- A node has a host network namespace (`node.netns`).
- A pod has one network namespace (`platform.pod_netns(pod)`).
- A process has one network namespace (`node.netns_of(pid)`), for example a container that is not a pod.
- Each is a `NetNS`.
- A command or a probe runs in the namespace, with the tools of the node.
- ktest-api enters a pod or a process namespace with `nsenter`. Thus a pod or a container needs no tools.
- The objects follow the real system.
  A part that an object has is an attribute (`node.netns`, `node.cri`), not a base class.

**Images and packages** (`registry.py`, `deb.py`).

- `Image(ref).file(path)` and `.extract(path, dest)` read files from a registry over HTTPS with
  httpx. No Docker is needed.
- `Repository(url).package(name)` and `Package(source).file(path)` read files from a .deb package
  with httpx and python-debian. No apt or dpkg is needed.

**Clients for other systems** (`osb.py`, `concourse.py`).
They are plain classes over the public API.
The constructor takes the settings.
The methods take the node or the object (section 9).

## 4. Calls

Each public function or method is a question or an action.
Its name tells which.

**A question** reads the state and changes nothing: `file()`, `has_file()`, `pods()`,
`reachable()`.

- "No", "none" and "not there" are answers (`False`, `[]`, `None`), not exceptions.
- A measurement is a question. It returns the data, also when the data shows a failure.
- Section 6 gives the rules.

**An action** changes something or waits for something: `apply()`, `reboot()`,
`wait.node_ready()`.

- If it cannot do its work, it raises.
- If it returns a value, the value is the result of the work (a `Boot`, a `Handle`), not a status.
- The one form that does not raise is `check=False`.
  It exists only where many callers expect the failure (`node.run`, `netns.run`, `cri.exec`, the waits).

**An expectation** (`expect_*`) judges data and returns an `Expectation` (name, ok, node,
evidence).
It records nothing.
The consumer decides what to do with it.

**Commands run as the SSH user.**

- `node.run(cmd)` runs `cmd` as it is.
- `node.run(cmd, sudo=True)` runs it under sudo.
- ktest-api adds no sudo to a command of the caller.
- A method that needs root for its own work uses sudo, and its docstring says "under sudo".
  Examples: `node.journal.entries()`, a probe with `nsenter`, `node.replace_file()`.
- docs/commands.md lists these methods.

**Durations** are seconds or strings ("10m").
Each remote call and each wait has a timeout.

**Wrappers** exist only for core operations (`k8s.create_namespace`, `k8s.set_labels`, `k8s.cordon`).
The general call (`k8s.apply` with a full manifest, `node.run`) always works.

## 5. Changes and undo

An action that changes the site returns a `Handle`.

- Just before the change, the action reads the old state.
- The handle keeps the old state in memory.
- `handle.undo()` restores it.
- Nothing calls `undo()` unless the caller calls it.

| Action | The handle keeps | `undo()` |
|---|---|---|
| `k8s.apply(m)` | for each object: its old manifest, or "did not exist" | applies the old manifest again, or deletes the object |
| `k8s.create_namespace(n)` | whether the namespace existed | deletes the namespace only if the call made it |
| `k8s.set_labels`, `k8s.set_annotations`, `k8s.patch` (merge or strategic) | the old value of each changed key | sets the old values again |
| `k8s.scale` | the old replica count | scales back |
| `k8s.cordon(node)`, `k8s.uncordon(node)` | the old value of `spec.unschedulable` | sets the old value again |
| `node.replace_file()` | the original file, kept on the node | moves the original back |
| `node.set_sysctl()` | the old value of the sysctl | writes the old value back |
| `node.load_module()`, `node.unload_module()` | whether the module was loaded | unloads or loads the module, only if the call changed it |
| `device.create_vfs()`, `device.remove_vfs()` | the old VF count | writes the old count back |
| `device.set_vf()` | the old values of the given settings of the VF | sets the old values again |
| `netns.add_vlan()`, `netns.add_address()`, `netns.add_route()` | the arguments of the change | deletes the interface, the address or the route |
| `netns.set_link()` | the old state of the interface | sets the old state again |
| `netns.move_link()`, `netns.rename_link()` | the old namespace and the old name | moves the link back, or gives it the old name |
| `netns.set_mtu()` | the old MTU | sets the old MTU again |
| `netns.delete_link()` | no handle: an undo cannot make each kind of link again | - |
| `interface.set_feature()`, `set_rings()`, `set_channels()` | the old values that ethtool shows | sets the old values again |
| `node.run(cmd)` | no handle: a command has no known inverse | - |

An undo restores the old state.
Thus an undo never deletes an object that existed before the change.
An action whose object is in the asked state already changes nothing, and its `undo()` does nothing.
The list of these actions and the exceptions is in [docs/errors.md](docs/errors.md#an-object-in-the-asked-state).

The handle is in memory.
If the process stops, the handle is lost.
A consumer that must clean up after a crash writes a cleanup that finds the state itself.
It passes `ignore_not_found=True`:

- `k8s.delete(..., ignore_not_found=True)` does not fail if the object does not exist.
- `k8s.uncordon(node, ignore_not_found=True)` sets `unschedulable` to false. A node that is not cordoned does
  not change.
- `node.restore_file(path, ignore_not_found=True)` moves the original back if it exists.

With `ignore_not_found=True`, an action that returns a `Handle` can find no object.
Then it returns a handle whose `undo()` does nothing.
Each failure other than `NotFound` still raises.

## 6. Questions, actions and errors

docs/errors.md is the user guide for these rules.

Questions:

- A question changes nothing.
- Not there gives `None`. None found gives `[]`. No gives `False`.
- A question never raises for "not there".
- A question still raises for each other failure: SSH, a command that fails for another cause, an
  API refusal, output of a wrong form, a timeout. Thus `None` never means "unknown".

Actions:

- An action raises a subclass of `Error` if it cannot do its work.
- A missing object is `NotFound`.
- An action on an object that must exist takes `ignore_not_found: bool = False`, as
  `kubectl delete --ignore-not-found`. True skips only `NotFound`.
- A call where "not found" cannot occur does not take the keyword.

A call on an object that is gone raises `NotFound`, also for a question: the question has no
receiver.
Examples: the namespace of a deleted pod, an interface, an image that the registry does not have.

Exceptions:

- Each exception class is in `errors.py`, and the package exports it.
- `except ktest_api.Error` catches each ktest-api failure and nothing else.
- A subclass exists only when a caller must handle it in code.
- The data is in fields: `.result` (`CommandFailed`, `WaitTimeout`), `.code` (`StatusError`, and
  the HTTP status of a client error).
- `KubeNotFound` is a `StatusError` with the code 404 and also a `NotFound`. Thus a caller can catch
  either.
- `Refused` tells that the `Limits` of the client refuse the call.
- The message tells what failed, where (the node or the object), and the cause (stderr, the API
  message).
- The original exception stays (`raise ... from e`).
- No bare `ValueError`, `KeyError`, `TypeError`, `IndexError`, `OSError`, `re.error` or `json.JSONDecodeError`
  escapes for a wrong output.
- A value of the caller with a wrong type raises `TypeError`, before anything runs.
- A docstring tells each subclass that the function raises, and when.
- `tests/test_contract.py` checks the rules for each public method.

docs/errors.md has the table of results for each situation.

## 7. Ctrl-C and timeouts

ktest-api installs no signal handler and has no interrupt API.

- Ctrl-C raises `KeyboardInterrupt` in the main thread, as in each Python program.
- A running call stops at once.
- `_proc.run_command` kills its child process (the whole process group) on each exception.
  Thus the remote command also stops.
- Locks are `with` blocks, so they are released.
- Later calls work.

`NodeGroup.run` waits for its threads in short steps.
Thus `KeyboardInterrupt` reaches the main thread.
The other threads end when their commands end.

Each call that waits has a timeout (`timeout=`).
There is no other way to stop a call from another thread.
A thread that must stop early uses a short timeout, or `wait.until(..., stopping=event)`.

## 8. Reboots

`node.reboot(via=<function>)` is one action:

1. ktest-api reads the boot ID over SSH.
2. `via()` starts the reboot.
   `via` is a function with no arguments.
   The default is `systemd-run --on-active=2 systemctl reboot` over SSH, under sudo.
3. ktest-api waits for a new boot ID, and returns the new `Boot`.
   If no new boot ID comes in time, it raises `WaitTimeout`.

The start of a reboot is code in the consumer, not a site setting.

- There are no reboot classes.
- A function is enough, for example `via=lambda: osb.cold_boot(node)`.
- `reboot()` does not ask for a confirmation, and it does not check the other nodes.
- A consumer that must not have two nodes down checks this before it calls `reboot()`.

## 9. Clients for other systems

The clients for other systems are `registry.py`, `deb.py`, `osb.py` and
`concourse.py`.

- There is one module for each system, at the top of `ktest_api`.
- A client is a plain class over the public API of `ktest_api`.
- Its constructor takes its settings.
- Its methods take the node or the object, and follow sections 2 and 4.
- ktest-api calls no code of a client.
- docs/clients.md tells how to write one.

**Gap:** `osb.py` has placeholder paths (`/nodes/<name>`, `./ilo_reboot.sh`).

## 10. All gaps

| Area | Today | Target | Section |
|---|---|---|---|
| `osb.py` | placeholder paths | open: needs the real OSB API | 9 |
| Names | `ktest-api`, the field manager `ktest`, the `KTEST_*` variables | open: a separate decision | 1 |
