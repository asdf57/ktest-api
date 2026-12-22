# Changes and undo

Back to the [README](../README.md).

## The Handle

A change returns a `Handle`.
The handle keeps the old state in memory:

| Change | `handle.undo()` |
|---|---|
| `k8s.apply(manifest)` | applies each old object again, or deletes an object that did not exist |
| `k8s.create_namespace(name)` | deletes the namespace, if the call made it |
| `k8s.set_labels`, `k8s.set_annotations`, `k8s.patch` (merge or strategic), `k8s.scale` | sets the old values of the changed keys |
| `k8s.cordon(node)`, `k8s.uncordon(node)` | sets the old value of `spec.unschedulable` |
| `node.replace_file(path, content)` | moves the original file back (also `node.restore_file(path)`) |
| `node.set_sysctl(name, value)` | writes the old value of the sysctl back |
| `node.load_module(name)` | unloads the module (`modprobe -r`), if the call loaded it |
| `node.unload_module(name)` | loads the module again (`modprobe`), if the call unloaded it |
| `device.create_vfs(count)` | writes 0 to `sriov_numvfs`: removes the VFs |
| `device.remove_vfs()` | writes the old count to `sriov_numvfs`: makes new VFs, with the default settings |
| `device.set_vf(index, ...)` | sets the old values of the changed settings of the VF |
| `netns.add_vlan(parent, vlan_id, name)` | deletes the VLAN interface |
| `netns.add_address(ifname, cidr)` | deletes that address only |
| `netns.set_link(ifname, up)` | sets the old state (up or down) |
| `netns.add_route(destination, via=, dev=)` | deletes that route |
| `netns.move_link(name, to, new_name=)` | moves the link back to this namespace, with its old name |
| `netns.rename_link(name, new_name)` | gives the link its old name |
| `netns.set_mtu(ifname, mtu)` | sets the old MTU |
| `interface.set_feature(name, on)` | sets the old value of the feature (`ethtool -K`) |
| `interface.set_rings(rx=, tx=)`, `interface.set_channels(rx=, tx=, other=, combined=)` | sets the old sizes of the given rings or queues (`ethtool -G`, `-L`) |

Nothing calls `undo()` unless the caller calls it.

An action whose object is in the asked state already changes nothing.
Its handle does nothing on `undo()`.
Example: `k8s.cordon(node)` of a cordoned node, then `undo()`: the node stays cordoned.
The list is in [Results, not found and errors](errors.md#an-object-in-the-asked-state).

`node.run()` and `ansible.play()` return no handle.
The caller knows how to undo its own command or play.

`netns.delete_link()` returns no handle.
An undo cannot make each kind of link again with all its settings.

## A cleanup after a crash

If the process stops, the handles are lost.
A program that must clean up after a crash does the cleanup at its start:

- It deletes its own objects by their names.
- It sets known good values.

`k8s.delete()`, `node.restore_file()` and the other actions raise `NotFound` if there is nothing to
remove.
Thus a cleanup gives `ignore_not_found=True`.
Then the cleanup can call these actions in each case.

With `ignore_not_found=True`, an action that returns a `Handle` can find no object.
Then its handle does nothing on `undo()`.
