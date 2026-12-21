# The real-output suite

The suite calls each public question of ktest-api against real sites.
It finds the differences between the fakes of the unit tests and real nodes.

## Why

The contract tests (`tests/test_contract.py`) prove the rules of ktest-api against fakes.
A fake can give an output that a real node does not give.
Examples:

- `journalctl --grep` exits 1 with no output when nothing matches.
- A fake gives an empty output for `crictl ps`, `ps` or `df`. A real node does not.

This suite checks the real outputs.

## What it does

For each site, the suite:

1. Opens the clients with `Limits(read_only=True, max_seconds=60)`.
2. Calls each question of `test_contract.CONTRACT` (the entries of the kind "question").
3. Calls the questions of a node one time for each node.
4. Calls some questions again with other arguments (`VARIANTS` in `run.py`), for example a journal match with no hit.
5. Judges each call.

The suite calls no action. It stops if the list of the questions has an action of `CONTRACT` or of
`NOT_WRITE_ACTIONS`. The read-only limits refuse a write action if one comes by mistake.
The suite does not call the clients of other systems (Osb, Concourse, registry, deb): a site file has no URL for them.

A call has one of these outcomes:

| Outcome | Meaning |
|---|---|
| `ok` | The call returns a value. |
| `documented` | The call raises a `ktest_api.Error` that its `Raises:` section names. |
| `undocumented` | The call raises a `ktest_api.Error` that its `Raises:` section does not name. A failure. |
| `bare` | The call raises an exception that is not a `ktest_api.Error`. A failure. |
| `skipped` | The site or the node has no object for the call, for example no kubeconfig or no device. |

Read each `documented` outcome. A question that raises `CommandFailed` on a healthy node can be a bug.

## How to run it

1. Copy `sites.example.yaml` to `sites.local.yaml`.
2. Write your sites in `sites.local.yaml`.
3. Run `make real`.

To run one site: `PYTHONPATH=src:tests:tests/real uv run python tests/real/run.py --site <name>`.

Without `sites.local.yaml`, `make real` tells how to make it and exits with 0.
`make real` exits with 1 if a call fails on a site.
`make test` does not run this suite: no file in `tests/real/` has a name that pytest collects.

A site with `container:` runs in a docker container. The suite copies `src`, `tests` and `docs` into a temporary
directory of the container, runs the site there, copies the outputs back, and removes the directory.

## The outputs

The outputs go to `tests/real/out/`:

- `<site>/summary.md`: a table of the calls of the site. The failures come first.
- `<site>/calls.json`: each call with its arguments, its outcome, its message and its duration.
- `<site>/raw/`: the node commands and the API answers of each call, with stdout and stderr.
- `cross-site.md`: the outcome of each call on each site, side by side. A drift between OS and tool versions shows here.

**The outputs can hold secrets**: journal lines, process arguments, file contents, Kubernetes objects.
git ignores `tests/real/out/` and `tests/real/sites.local.yaml`. Do not commit them.

## A real output as a fake fixture

The suite does not change a fake or a fixture.
To use a real output in a unit test:

1. Copy the part of the output that the test needs from `out/<site>/raw/`.
2. Remove each secret, each name of a machine and each address.
3. Review the result.
4. Add it to the fake or to `tests/fixtures/` in a normal change.

## How to remove it

1. Delete `tests/real/`.
2. Delete the `real` target and its name in `.PHONY` in the `Makefile`.
3. Delete the lines of `tests/real/` in `.gitignore`.
4. Delete the section "The real-output suite" in `README.md`.
