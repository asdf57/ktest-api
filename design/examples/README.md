# Sketches of the target design

These scripts show ktest-api as a generic API after the planned change (`DESIGN.md`). They do not
run today: they use calls that do not exist yet (`Handle` from each change, `interrupt()` and
`cancel()`, no `undo=`). `make test` does not read this directory. When the change is complete,
the sketches go to `demos/`, and this directory goes.

None of the scripts is about tests. Each one is a plain program that uses ktest-api to act on a
site.

| Script | Shows |
|---|---|
| `node_facts.py` | reads only: SSH, the API and the journal of each node. Commands run as the SSH user. |
| `deploy_and_probe.py` | a change and its cleanup in the script's own `try/finally`, with `handle.undo()`; the script's own labels |
| `rolling_reboot.py` | a reboot policy in the script (one node at a time, the others Ready); the script's own SIGINT handler with `interrupt()` and `cancel()` |
| `label_nodes.py` | a change that stays: ktest-api does not undo it at the end |

## What ktest-api does not do

- It does not record a change, and it does not undo a change by itself. A script that wants the
  old state back calls `handle.undo()`.
- It does not add labels or names to the objects of the script.
- It does not ask before a reboot, and it does not check other nodes.
- It does not add sudo to a command. `node.run(cmd, sudo=True)` adds it.
- It installs no signal handler, and it calls no code of the script.
- It prints nothing, unless the script gives `out=`.

The one automatic step: a session that the script did not close closes when Python exits. It stops
the local ssh processes. It changes nothing on the site.
