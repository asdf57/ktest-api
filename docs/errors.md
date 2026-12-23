# Results, not found and errors

Back to the [README](../README.md).

These rules apply to each public function and method of ktest-api.

## Questions

A question asks about the state and changes nothing.

The name of a question is a noun, an adjective, or a name with `is_` or `has_`.
Examples: `node.file()`, `k8s.get()`, `node.reachable()`.

A question never raises for "not there".
It returns one of these answers:

| The question        | It returns |
|---------------------|------------|
| finds no object     | `None`     |
| finds no items      | `[]`       |
| has the answer "no" | `False`    |

A question raises for each other failure.
Examples:

- SSH does not reach the node.
- A command fails for a different cause (permission denied, a missing tool).
- The API refuses the call (403, 500).
- The output has a wrong form.
- The time runs out.

Thus `None` always means "not there".
It never means "unknown".

A question about the items of a thing has two answers for "nothing":

- `None`: the thing does not exist. Examples: `device.vfs()` and `vf_count()` of a device that is not a
  PF, `dpkg.files()` of a package that is not installed, `netns.fdb()` of an interface that is not there,
  `nodes.group()` of a group that is not in the inventory, `nodes.others()` of a node that is not there,
  `journal.entries(boot=n)` and `kernel_problems(boot=n)` of a boot that is not in the journal.
- `[]` (or an empty group): the thing exists and has no items. Examples: a PF with no VF, a group with
  no node of the site. An empty `Journal`: the boot is in the journal, and no entry matches.

`Repository.versions(name)` gives `[]` for a package that the index does not have: the thing that you
ask about is the repository, and it exists.

### Not there, not supported and a missing tool

A node command tells "not there" or "not supported" only in the text of its error.
One module reads these texts: `ktest_api._stderr`.
Each text is a named constant there, for example `NO_PATH` ("No such file", "Not a directory").

The rules:

- The match of a text ignores the case.
  Thus "Operation Not Supported" and "Operation not supported" give the same answer.
- Only a failed command tells an answer: the exit code is not 0.
- A failed command with an empty stderr tells nothing. It raises `CommandFailed`.
- "Not supported by the driver or the kernel" is `None`.
  Examples: `rings()`, `features()`, `module()` and `devlink_info()`.
- A tool that is not installed (exit code 127) is a failure. It always raises `CommandFailed`.
  This is also true when the stderr has a text of "not there".
  Example: `node.mlnx_ofed_version()` raises `CommandFailed` if `ofed_info` is not installed.

A probe is a measurement:

- A failed `ip route get`, ping or tcpdump goes into `result.errors`. The probe returns its result.
- A ping that fails and gives no summary has `sent` 0, and its cause is in `result.errors`.
- A missing `ip` or `ping` (exit code 127) raises `CommandFailed`.
- A ping that exits with 0 and gives no summary raises `JSONError`.

A returned object is a typed class.
See [the raw flag](objects.md#the-raw-flag) for `.raw`.

## Actions

The name of an action is a verb: `k8s.delete()`, `node.reboot()`.

If an action cannot do its work, it raises a subclass of `ktest_api.Error`.

An object that does not exist gives `NotFound`.

### An object in the asked state

The rule for an action whose object is in the asked state already:

- The action succeeds. It changes nothing.
- It returns a `Handle` whose `undo()` does nothing.
- Thus `undo()` never undoes a change that the call did not make.

Examples:

- `node.load_module("8021q")` of a loaded module. Its `undo()` does not unload the module.
- `netns.set_mtu("eth0", 1500)` on an interface with the MTU 1500.
- `device.remove_vfs()` on a PF with no VF.

A different state in the way is not the asked state. Then the action raises, as before.
Examples:

- `device.create_vfs(2)` on a PF with 1 VF raises `InvalidValue`.
- `netns.add_vlan("eth0", 100, "v100")` raises `CommandFailed` ("File exists") if `v100` is a different
  interface.

#### The actions that follow the rule

| Action | The asked state |
|---|---|
| `device.create_vfs(count)` | the PF has `count` VFs |
| `device.remove_vfs()` | the PF has no VF |
| `device.set_vf(index, ...)` | each given setting has the given value |
| `interface.set_feature(name, on)` | the feature has the value, also a fixed feature |
| `interface.set_rings()`, `interface.set_channels()` | each given size or count is the current value |
| `k8s.scale(kind, name, namespace, replicas)` | `spec.replicas` is `replicas` |
| `k8s.cordon(node)`, `k8s.uncordon(node)` | `spec.unschedulable` has the value (no field is false) |
| `node.load_module(name)`, `node.unload_module(name)` | the module is loaded, or not loaded |
| `netns.add_vlan(parent, vlan_id, name)` | `name` is a VLAN interface on `parent` with `vlan_id` |
| `netns.add_address(ifname, cidr)` | the interface has the address with the same prefix length |
| `netns.set_link(ifname, up)` | the interface is up, or down |
| `netns.add_route(destination, via=, dev=)` | the main table has a unicast route to `destination` with no metric, the gateway `via` and the interface `dev` (each interface if `dev` is None) |
| `netns.rename_link(name, new_name)` | `new_name` is `name` |
| `netns.set_mtu(ifname, mtu)` | the interface has the MTU |

`device.set_vf()` sends only the settings that have another value now.
Its `undo()` sets the old values of these settings only.
Thus a VLAN that does not change keeps its QoS.

#### The exceptions

These actions do not follow the rule.
They run the change again, or they raise:

| Action | Why |
|---|---|
| `k8s.apply()`, `k8s.create_namespace()`, `k8s.set_labels()`, `k8s.set_annotations()`, `k8s.patch()` | The API server fills defaults. Thus "the same object" cannot be judged reliably. The call always sends the change. |
| `node.set_sysctl()` | Some sysctls act on each write, for example `vm.drop_caches`. The call always writes. |
| `node.replace_file()` | It keeps its behavior for now: the owner has an open question. |
| `netns.move_link()` | The link is named in the source namespace. A link that is in the target namespace already gives `NotFound`. |
| `k8s.delete()`, `netns.delete_link()`, `node.restore_file()`, `cri.remove()`, `cri.remove_sandbox()` | A delete keeps `NotFound` for an object that is not there. `ignore_not_found=True` skips it. |
| `cri.stop()`, `cri.stop_sandbox()` | They return no `Handle`: ktest-api cannot start a container again. A stop of a stopped container works. |

Some actions have no asked state to compare: `ansible.play()`, `k8s.rollout_restart()`, `node.reboot()`,
`systemd.restart()`, `cri.exec()`, `cri.pull()` and `osb.cold_boot()`.
Each call does its work again.

`IN_STATE` in `tests/test_contract.py` gives each write action its class.
A new write action with no class fails the tests.

## Two keywords

`ignore_not_found=True`:

- An action on an object that must exist skips only `NotFound`.
- It works as `kubectl delete --ignore-not-found`.
- Each other failure still raises.

`check=False`:

- It is the one form that returns the result in place of an exception.
- These calls have it: `node.run()`, `netns.run()`, `cri.exec()`, `wait.node_ready()`,
  `wait.pods_settled()`, `wait.pods_ready()`, `wait.new_boot()` and `wait.until()`.

## None or NotFound

`None` tells that the thing that you ask about is not there.

`NotFound` tells that the object that you call is not there:

```python
eth = node.netns.interface("eth1")  # None: there is no eth1
eth.rings()                         # None: the driver shows no ring sizes
eth.rings()                         # NotFound: eth1 was deleted after the first call
```

## One result for each situation

| Situation | Question | Action |
|---|---|---|
| The object or the name does not exist | `None`, `[]` or `False` | `NotFound`, unless `ignore_not_found=True` |
| The object that you call is gone (a pod namespace, an interface, an image) | `NotFound` | `NotFound` |
| A value of the caller has a wrong form | `InvalidValue`, before anything runs | `InvalidValue`, before anything runs |
| A value of the caller has a wrong type | `TypeError`, before anything runs | `TypeError`, before anything runs |
| The `Limits` of the client refuse the call | `Refused`, before the request goes out | `Refused`, before the request goes out |
| A command fails | `CommandFailed` | `CommandFailed` (`check=False`: the result) |
| SSH, the API or an HTTP server does not answer | `Unreachable` | `Unreachable` |
| The time runs out | `WaitTimeout` | `WaitTimeout` (a wait with `check=False`: the result) |
| The API refuses the call | `StatusError` (`.code`), or the class of the client (`.code`) | the same |
| The output has a wrong form | `JSONError`, or the class of the client | `JSONError`, or the class of the client |

A wrong type raises TypeError.
For example, a list where the method expects a str, or a str where it expects a list.
The message names the parameter and the type that it got.
The rules of each kind of value are in [Checked values](values.md).

The order of the checks of an action:

1. `Limits.read_only` refuses a write action first: `Refused`, also for a bad argument.
2. The arguments: `TypeError` or `InvalidValue`.
3. The action runs.

A wrong output never gives a bare `ValueError`, `KeyError`, `TypeError`, `IndexError`, `OSError`, `re.error`
or `json.JSONDecodeError`.

A wrong output never gives an empty result.

## Lines of ssh and sudo in the stderr

ssh and sudo write some lines to the stderr also when the command works.
These lines are not output of the command.
The SSH client of ktest-api removes them from the stderr of each node command:

- `Warning: Permanently added ... to the list of known hosts.` (ssh with `UserKnownHostsFile=/dev/null`)
- `** WARNING: connection is not using a post-quantum key exchange algorithm.` and its two `** ` lines
  (OpenSSH 10.1 and later)
- `sudo: unable to resolve host ...` (the host name of the node is not in `/etc/hosts`)

Thus `Result.stderr` has only the lines of the command.
A question that must know each stderr line (for example "No such file") gives the same answer with these
lines and without them.
Each other stderr line stays, and a real error still raises.

The client logs each removed line at the DEBUG level of the logger "ktest_api".
The list is `ktest_api._ssh.NOISE_PATTERNS`.

## The exceptions

| Exception | When | Data |
|---|---|---|
| `Error` | The base of all. Also: a local file or directory that ktest-api cannot write, and a failure of the tcpdump thread of a probe. | |
| `NotFound` | An action, or a call on an object, finds no object. | |
| `InvalidValue` | A value of the caller has a wrong form. Nothing runs. | |
| `Refused` | The `Limits` of a client refuse a call. The refused request does not go out. | |
| `CommandFailed` | A command on a node fails (`check=True`). | `.result`: rc, stdout, stderr |
| `Unreachable` | SSH, the API or an HTTP server does not answer. | |
| `WaitTimeout` | A wait, a command or a request runs out of time. | `.result`: ok, elapsed, state |
| `JSONError` | The output of a command or an API has a wrong form. | |
| `KubeError` | The kubeconfig is not valid, or the Kubernetes API does not know the kind. | |
| `StatusError` | A `KubeError` with an error answer of the API. | `.code`, `.reason` |
| `KubeNotFound` | A `StatusError` with the code 404. It is also a `NotFound`. | `.code`, `.reason` |
| `AnsibleError` | `ansible-playbook` or `ansible-inventory` is not found or fails. | |
| `RegistryError` | A registry refuses a request, or an image layer has a wrong form. | `.image`; `.code`: the HTTP status, or 0 |
| `DebError` | An apt repository refuses a request, or a .deb package or an index has a wrong form. | `.code`: the HTTP status, or 0 |
| `OsbError` | The OSB API refuses a request, or the cold boot script fails. | `.code`: the HTTP status, or 0 |
| `ConcourseError` | Concourse refuses the login or a request, or an answer has a wrong form. | `.code`: the HTTP status, or 0 |

`except ktest_api.Error` catches each failure of ktest-api and nothing else.

### The state of a WaitTimeout

`WaitTimeout.result` is a `WaitResult`.
Its `state` is always the last state that the call saw:

| The call | The state |
|---|---|
| `wait.node_ready()`, `wait.new_boot()` | `ready`, `boot_id` and `unschedulable` of the node, or the text of the last API error |
| `wait.pods_settled()`, `wait.pods_ready()` | the counts and the pods of the last list, or `{"error": ...}` with the last API error |
| `wait.until()` | the last value of `status()` if the call gives `status`, else the last value of `fn()` |
| `node.reboot()` | the last read: `{"boot_id": ...}` or `{"error": ...}` (the failure of the read), and `down_seen` (a read failed at one time) |
| a node command, `Osb.cold_boot()`, `ansible-inventory` | `{"stdout": ..., "stderr": ...}`: the last 500 characters of each stream, or `"not sent: ..."` if the deadline ended before the command |
| a request of the Kubernetes client or of an HTTP client | the text of the cause, or `"not sent: ..."` if the deadline ended before the request |
| `k8s.delete(wait=...)` | `"present"`: the object is still there |

`Error` is also raised for a local file or directory that ktest-api cannot write.
Examples: `node.pull()`, `extract()` and the directory of `share_connections`.

All the classes are in `ktest_api.errors`.
The package exports each class.

Some classes have a second base class:

- `WaitTimeout` is also a `TimeoutError`.
- `JSONError` is also a `LookupError`.
- `InvalidValue` is also a `ValueError`.

Each exception keeps its cause in `__cause__`.

The `Raises:` section of each docstring lists each class that the method raises.
Example: `help(node.file)`.

## Example

```python
from ktest_api import NotFound, StatusError

api.k8s.delete("v1", "Pod", "web", "demo", ignore_not_found=True)   # a cleanup: gone is good
node.restore_file("/etc/hosts", ignore_not_found=True)

res = api.wait.node_ready("w1", timeout="5m", check=False)          # no exception on a timeout
if not res.ok:
    print("not ready:", res.state)

try:
    api.k8s.patch("v1", "Node", "w1", {"metadata": {"labels": {"a": "b"}}})
except NotFound:
    ...                                                             # no node w1
except StatusError as e:
    print(e.code, e.reason)                                         # 403 Forbidden
```

## How the tests check this

`tests/test_contract.py` checks these rules for each public method.

`tests/test_docs.py` checks that each function has a docstring that tells its returns and its raises.
It also checks that the docstring names each class of a `raise` statement in the function.
