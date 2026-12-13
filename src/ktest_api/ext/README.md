# Extensions

An extension adds the methods of one product or one system to the API. The
core API (`Node`, `Pod`, `k8s`, `wait`) stays generic. All knowledge of the
product is in the extension.

## The two kinds

| Kind | Wraps | Base class | Example |
|---|---|---|---|
| Node extension | one node: a system on the node, or a system that knows the node (a BMC, an inventory API) | `NodeExtension`, gives `self.node` | `osb.py`: `Osb(node).entry()` |
| Cluster extension | the API: a product or a custom resource on the cluster | `ClusterExtension`, gives `self.api` | `shields.py`: `Shields(api).pods()` |

An extension is a plain class. It needs no registration. Make it where you need
it:

```python
from ktest_api.ext.osb import Osb, OsbColdBoot
from ktest_api.ext.shields import Shields

Osb(node).entry().lom                          # a question to the OSB API about the node
node.reboot(via=OsbColdBoot())                 # a reboot method of the extension
shields = Shields(api)                         # api: a ktest-api session, or t in a ktest test
t.check(shields.expect_all_protected(namespace="a"))
t.wait.until(lambda: shields.expect_all_protected(namespace="a"), timeout="1m")
```

## The form of an extension

- **One module for each product or system:** `ext/<name>.py`. Put the constants
  of the product (API version, kind, namespace, labels) at the top of the module.
- **Only the public API:** import from `ktest_api` and `ktest_api.ext`, not from
  the private modules (`_api`, `_json`). An extension outside ktest-api has only
  the public API. The extensions in `ext/` use the same API, so they show that it
  is sufficient.
- **The constructor** gets the node or the API only. The scope (a namespace, a
  selector) is a keyword of each method, not of the constructor.
- **Each method gets its own data.** It calls `self.api` or `self.node` each
  time. Thus a wait that calls it again sees new data.
- **Questions, actions and checks:**
  - A question returns data: `Json`, `Pod`, `Node`, a plain value or a small
    dataclass. "No" and "not there" are answers (`False`, `None`, `[]`).
  - An action has a verb as its name. It raises an exception if it cannot do
    its work. A change returns a `Handle` with the old state, if it can restore
    it. It undoes nothing by itself.
  - A check has the name `expect_<expected result>`. It returns an
    `Expectation` with the evidence. It records nothing: the caller gives it to
    `t.check` or to `wait.until`.
- **Errors:** raise `KtestError` or a subclass. The message tells what failed,
  where (the node or the object), and the cause. Keep the cause:
  `raise KtestError(...) from e`.
- **Reboots:** a reboot method of the extension is a subclass of `RebootMethod`
  in the same module (`OsbColdBoot`).
- **No callbacks:** ktest-api calls no code of an extension. An extension that
  must know about a reboot gets the data from the node (for example the boot ID).
- **No core changes:** do not add the kind, its fields or its labels to the core
  `k8s` API.

## A product on the cluster

A cluster extension wraps a product that is installed on the cluster. The
extension does not install the product, and ktest-api does not contain its
manifests. Tests and demos expect the product to be there, like any other part
of the cluster.

Shields is such a product. A Shield (`shields.ktest.io/v1`) is a namespaced
custom resource. `spec.protect` is the requested state. The controller (the pods with
`app=shield` in `shields-system`) sets `status.protected` to the same value.
`make kind` in ktest installs it on the kind cluster (`hack/shields.yaml` in
ktest).

## Where an extension goes

- In `ktest_api/ext/`: an extension that is a part of ktest-api, with unit tests
  in `tests/test_ext.py` and a demo in `demos/`.
- Next to the tests that use it (`scenarios/<family>/lib/` in ktest): an
  extension for one family of tests only.

## Tests

Test an extension with the fake engine in `tests/_fake.py`. `self.answer(method,
value)` sets what an engine call returns, for example `k8s_list` for
`api.k8s.list`. `self.calls` records each call and its params. `ShieldsTest` in
`tests/test_ext.py` is an example.
