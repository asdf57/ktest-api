"""Ansible plays, with their output in the log, and the groups and the vars of the inventory."""

import json
import logging
import os
import shutil
from collections.abc import Callable
from typing import Any

from .._current import KtestError
from .proc import Context, run_command
from .site import AnsibleCfg, SiteError, group_hosts, list_inventory

log = logging.getLogger("ktest_api.ansible")


class AnsibleError(KtestError):
    """An Ansible run failed."""


class Runner:
    def __init__(self, cfg: AnsibleCfg) -> None:
        self.cfg = cfg

    def available(self) -> None:
        """Check that ansible-playbook is available.

        Raises AnsibleError if ansible-playbook is not found."""
        if shutil.which(self.cfg.playbook) is None:
            raise AnsibleError(f"{self.cfg.playbook} not found")

    def resolve(self, play: str) -> str:
        """Returns the path of the play: absolute, or relative to the project directory."""
        if os.path.isabs(play) or not self.cfg.project_dir:
            return play
        return os.path.join(self.cfg.project_dir, play)

    def play(
        self, ctx: Context, play: str, limit: str, vars_: dict[str, Any] | None, env: dict[str, str] | None
    ) -> None:
        """Run one play on the hosts in limit, with the extra vars as JSON. Each output line goes to
        the log.

        Raises AnsibleError if the play fails."""
        args = [self.resolve(play)]
        if self.cfg.inventory:
            args += ["-i", self.cfg.inventory]
        if limit:
            args += ["-l", limit]
        if vars_:
            args += ["-e", json.dumps(vars_)]
        environ = dict(os.environ)
        environ.update({"ANSIBLE_FORCE_COLOR": "0", "PYTHONUNBUFFERED": "1"})
        environ.update(env or {})
        log.info("ansible| %s %s", self.cfg.playbook, " ".join(args))
        tail: list[str] = []
        try:
            done = run_command(
                ctx,
                [self.cfg.playbook, *args],
                cwd=self.cfg.project_dir or None,
                env=environ,
                on_line=lambda text: self._line(text, tail),
                merge_stderr=True,
            )
        except FileNotFoundError as e:
            raise AnsibleError(f"running {self.cfg.playbook}: {e}") from None
        if done.rc != 0:
            status = "killed" if done.killed else f"exit status {done.rc}"
            raise AnsibleError(f"play {play} failed ({status}); last lines:\n" + "\n".join(tail))

    def _line(self, text: str, tail: list[str]) -> None:
        """Log a line of the play, and keep the last 20 lines in `tail`."""
        if not text.strip():
            return
        log.info("ansible| %s", text)
        tail.append(text)
        del tail[:-20]

    def inventory(self) -> dict[str, Any]:
        """The hosts of the site inventory, with their groups and hostvars.

        Raises AnsibleError if the site has no inventory, or ansible-inventory fails."""
        return parse_inventory(self._list(export=False))

    def group_vars(self) -> dict[str, dict[str, Any]]:
        """The vars of each inventory group, not merged with the vars of the hosts or of other groups.

        Raises AnsibleError if the site has no inventory, or ansible-inventory fails."""
        return parse_group_vars(self._list(export=True))

    def _list(self, export: bool) -> dict[str, Any]:
        if not self.cfg.inventory:
            raise AnsibleError(
                "the site has no Ansible inventory (Platform(inventory=...)); node groups and vars come from it"
            )
        binary = "ansible-inventory"
        if "/" in self.cfg.playbook:  # ansible-inventory is next to ansible-playbook
            binary = os.path.join(os.path.dirname(self.cfg.playbook), binary)
        try:
            return list_inventory(self.cfg.inventory, binary, self.cfg.project_dir or None, export=export)
        except SiteError as e:
            raise AnsibleError(str(e)) from None


def parse_group_vars(listing: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Returns the vars of each group from the output of `ansible-inventory --list --export`."""
    return {group: dict(data.get("vars") or {}) for group, data in listing.items() if group != "_meta"}


def parse_inventory(listing: dict[str, Any]) -> dict[str, Any]:
    """Returns the output of `ansible-inventory --list` as {"hosts": {host: {"groups", "hostvars"}}}."""
    hostvars: dict[str, Any] = (listing.get("_meta") or {}).get("hostvars") or {}
    hosts: dict[str, dict[str, Any]] = {name: {"groups": [], "hostvars": v or {}} for name, v in hostvars.items()}
    for group in listing:
        if group == "_meta":
            continue
        for name in group_hosts(listing, group, set()):
            h = hosts.setdefault(name, {"groups": [], "hostvars": {}})
            if group != "all" and group not in h["groups"]:
                h["groups"].append(group)
    for h in hosts.values():
        h["groups"].sort()
    return {"hosts": hosts}
