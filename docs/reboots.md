# Reboots

Back to the [README](../README.md).

`node.reboot(via=...)` is one action with three steps:

1. It reads the boot ID.
2. It calls `via()`.
   `via` is a function with no arguments.
   It starts the reboot and returns.
   It raises an exception if the reboot did not start.
3. It waits for a new boot ID.

`node.reboot()` returns the `Boot` when the node answers with a new boot ID.

- If no new boot ID comes in time, it raises `WaitTimeout`.
- It does not ask, and it does not check the other nodes.
- The log names the function. A lambda shows as `<lambda>`.

Without `via`, the node reboots with `systemctl reboot` over SSH, under sudo.

```python
node.reboot()                                                      # systemctl reboot over SSH, under sudo (the default)
node.reboot(via=lambda: osb.cold_boot(node))                       # a client method: osb = Osb(url, cert=...)
node.reboot(via=lambda: subprocess.run(["./bmc-cycle.sh", node.address], check=True))  # a command here
node.reboot(via=lambda: node.run("reboot -f", sudo=True))          # a command on the node
node.reboot(via=power_cycle)                                       # your own function: def power_cycle() -> None: ...
subprocess.run(["./bmc-cycle.sh", node.address], check=True)      # no node.reboot(): ktest-api does not see a reboot
node.run("systemd-run --on-active=2 systemctl reboot", sudo=True)  # no node.reboot(): ktest-api does not see a reboot
```

The last two lines reboot the node without `node.reboot()`.
Then the caller waits for the new boot itself, for example with
`api.wait.new_boot(node, old_boot_id)`.
