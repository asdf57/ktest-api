"""Create the VFs of one PF, change the settings of one VF, and undo each change with its Handle. It also
shows two rules of the actions: create_vfs() with the count of the PF changes nothing, and create_vfs() with
another count on a PF with VFs raises InvalidValue (the kernel changes the count only from 0).

    python demos/sriov_vfs.py

The actions write under sudo. Give a PF with no VFs that carries no traffic (KTEST_PF: its PCI address).
The demo undoes each change in a `finally`.
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")
PF = os.environ.get("KTEST_PF", "0000:04:00.1")  # the PCI address of a PF with no VFs
COUNT = 2
VLAN = 100

log = logging.getLogger("sriov_vfs")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        pf = next((d for d in node.devices() if d.address == PF), None)
        if pf is None or pf.role != "pf":
            raise SystemExit(f"{NODE}: {PF} is not a PF with an interface")
        log.info("%s: %s has %s", node.name, PF, pf.vf_count())
        created = pf.create_vfs(COUNT)  # returns when the write returns; it does not wait for the VF interfaces
        try:
            log.info("%s: %s has %s after create_vfs(%d)", node.name, PF, pf.vf_count(), COUNT)
            pf.create_vfs(COUNT).undo()  # the PF has COUNT VFs already: no write, and undo() does nothing
            log.info("%s: %s has %s after create_vfs(%d) again and undo()", node.name, PF, pf.vf_count(), COUNT)
            try:
                pf.create_vfs(COUNT + 1)
            except ktest_api.InvalidValue as e:
                log.info("create_vfs() with another count on a PF with VFs: InvalidValue: %s", e)
            changed = pf.set_vf(0, vlan=VLAN, trust=True)
            try:
                log.info("%s: VF 0 after set_vf(): %s", node.name, (pf.vfs() or [None])[0])
            finally:
                changed.undo()  # sets the old VLAN and the old trust again
            log.info("%s: VF 0 after undo(): %s", node.name, (pf.vfs() or [None])[0])
        finally:
            created.undo()  # writes 0: nothing undoes the change unless the caller calls undo()
        log.info("%s: %s has %s after undo()", node.name, PF, pf.vf_count())


if __name__ == "__main__":
    main()
