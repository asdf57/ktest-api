"""Ansible plays on the hosts of an inventory, with their output in the log, and the groups and the
vars of the inventory (ansible-playbook and ansible-inventory)."""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import _values
from ._inventory import ansible_command, ansible_env, group_hosts, list_inventory
from ._json import plain
from ._proc import Deadline, run_command
from ._util import abs_path, name_of
from .errors import AnsibleError, InvalidValue, NotFound
from .limits import Limits, refuse_write

if TYPE_CHECKING:
    from .node import Node

log = logging.getLogger("ktest_api.ansible")


def _host_pattern(limit: "Node | str | None") -> str | None:
    """Returns the host pattern of a play: the name of the node, the str, or None for no pattern. "" is not "no
    pattern": the play would run on each host. Raises InvalidValue for "", and TypeError if the value is not a
    Node, a str or None."""
    if limit is None:
        return None
    return _values.optional_filter(name_of(limit, "limit"), "limit")


def _plain_map(m: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Returns a mapping of JSON-shaped values as a dict of plain JSON values, or None for None. Raises
    TypeError if the value is not a mapping or None, and InvalidValue if a value is not JSON-shaped."""
    if m is None:
        return None
    return {str(k): plain(v) for k, v in _values.mapping(m, "vars").items()}


@dataclass(frozen=True)
class InventoryEntry:
    """One host of the Ansible inventory, from ansible-inventory --list."""

    name: str  # the name in the inventory: a host name or an address
    groups: list[str]  # the groups of the host, also through child groups, sorted; without "all"
    hostvars: dict[str, Any]  # the merged vars, as a play sees hostvars[name]: the raw data of ansible-inventory


class Ansible:
    """Ansible plays on the hosts of an inventory, with ansible-playbook, and the groups and vars of the
    inventory, with ansible-inventory. Each output line of a play goes to the log ("ansible| ...").

    inventory: the Ansible inventory file.
    project_dir: the directory of the plays, where ansible-playbook and ansible-inventory run. A relative
        play path is relative to it. Default: the directory of the inventory.
    limits: the guards (ktest_api.Limits). With read_only, play() raises Refused before it runs anything.
        Default: no limits."""

    def __init__(self, inventory: str, *, project_dir: str | None = None, limits: Limits | None = None) -> None:
        """Keep the paths and the limits. It reads no file and runs nothing.

        Raises:
            TypeError: inventory is not a str, project_dir is not a str or None, or limits is not a Limits or
                None.
            InvalidValue: project_dir is "": give a directory, or None for the directory of the inventory."""
        self.limits = Limits() if limits is None else _values.instance(limits, Limits, "limits")
        self.inventory_path = abs_path(_values.plain_text(inventory, "inventory"))
        project = _values.optional_filter(project_dir, "project_dir")
        if project is not None:
            _values.plain_text(project, "project_dir")
        self.project_dir = abs_path(project) if project else os.path.dirname(self.inventory_path)
        self._playbook = ansible_command("ansible-playbook")

    def play(
        self,
        play: str,
        limit: "Node | str | None" = None,
        vars: Mapping[str, Any] | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        """Run an Ansible play. A relative path is relative to project_dir. A play has no undo: to undo a play,
        run a play that undoes it. limit gives -l: the Ansible host pattern. It is the one parameter of
        ktest-api with the name `limit` that does not count items: it keeps the term of Ansible. vars gives
        -e as JSON. The play has no time limit.

        Raises:
            Refused: Limits.read_only is True (the first check). Nothing runs.
            InvalidValue: a value in vars is not JSON-shaped, or limit is "". Nothing runs.
            TypeError: play is not a str, limit is not a Node, a str or None, vars is not a mapping or None,
                or env is not a dict of str to str or None. Nothing runs.
            NotFound: the play does not exist.
            AnsibleError: ansible-playbook is not found or cannot start, or the play fails (an exit code
                that is not 0). The message has the last 20 lines of the output."""
        refuse_write(self.limits, f"ansible {play}", "play()")
        if not _values.plain_text(play, "play"):
            raise InvalidValue('play is "": give the path of an Ansible play')
        name = _host_pattern(limit)
        if name is not None:
            _values.plain_text(name, "limit")
        extra = _plain_map(vars)
        environ = dict(os.environ)
        environ.update({"ANSIBLE_FORCE_COLOR": "0", "PYTHONUNBUFFERED": "1"})
        if env is not None:
            for k, v in _values.text_map(env, "env").items():
                environ[_values.plain_text(k, "a key of env")] = _values.plain_text(v, f"env[{k!r}]")
        if shutil.which(self._playbook) is None:
            raise AnsibleError(f"{self._playbook} not found")
        path = play if os.path.isabs(play) else os.path.join(self.project_dir, play)
        if not os.path.exists(path):
            raise NotFound(f"play {play}: {path} does not exist")
        args = [path, "-i", self.inventory_path]
        if name is not None:
            args += ["-l", name]
        if extra:
            args += ["-e", json.dumps(extra)]
        log.info("ansible| %s %s", self._playbook, " ".join(args))
        tail: list[str] = []
        try:
            with ansible_env(environ) as run_env:
                done = run_command(
                    Deadline(),
                    [self._playbook, *args],
                    cwd=self.project_dir,
                    env=run_env,
                    on_line=lambda text: _line(text, tail),
                    merge_stderr=True,
                )
        except OSError as e:
            raise AnsibleError(f"running {self._playbook}: {e}") from e
        if done.rc != 0:
            status = "killed" if done.killed else f"exit status {done.rc}"
            raise AnsibleError(f"play {play} failed ({status}); last lines:\n" + "\n".join(tail))

    def inventory(self) -> dict[str, InventoryEntry]:
        """The hosts of the inventory with their groups and hostvars, from ansible-inventory --list.

        Returns:
            Each host by its inventory name.

        Raises:
            AnsibleError: ansible-inventory is not found or fails.
            JSONError: the output of ansible-inventory has a wrong form.
            WaitTimeout: ansible-inventory does not end in 300 s."""
        return parse_inventory(self._list(export=False))

    def group_vars(self) -> dict[str, dict[str, Any]]:
        """The vars of each inventory group, not merged with the vars of the hosts or of other groups.

        Returns:
            {group: {var: value}}.

        Raises:
            AnsibleError: ansible-inventory is not found or fails.
            JSONError: the output of ansible-inventory has a wrong form.
            WaitTimeout: ansible-inventory does not end in 300 s."""
        return parse_group_vars(self._list(export=True))

    def _list(self, export: bool) -> dict[str, Any]:
        """Returns the output of ansible-inventory --list (with --export if export). Raises AnsibleError,
        WaitTimeout or JSONError, as list_inventory."""
        return list_inventory(self.inventory_path, "", self.project_dir, export=export)


def _line(text: str, tail: list[str]) -> None:
    """Log a line of a play, and keep the last 20 lines in `tail`. It skips an empty line. Raises
    nothing."""
    if not text.strip():
        return
    log.info("ansible| %s", text)
    tail.append(text)
    del tail[:-20]


def parse_group_vars(listing: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Read the vars of each group from the output of `ansible-inventory --list --export`.

    Returns:
        {group: {var: value}}. A group with no vars has {}. A null group (list_inventory allows it) has {}.

    Raises:
        Nothing for an output that ansible-inventory gives (list_inventory checks its form)."""
    return {group: dict((data or {}).get("vars") or {}) for group, data in listing.items() if group != "_meta"}


def parse_inventory(listing: dict[str, Any]) -> dict[str, InventoryEntry]:
    """Read the hosts, their groups and their hostvars from the output of `ansible-inventory --list`.

    Returns:
        Each host by its inventory name. The groups are sorted and do not contain "all".

    Raises:
        Nothing for an output that ansible-inventory gives (list_inventory checks its form)."""
    hostvars: dict[str, Any] = (listing.get("_meta") or {}).get("hostvars") or {}
    hosts = {name: InventoryEntry(name, [], v or {}) for name, v in hostvars.items()}
    for group in listing:
        if group == "_meta":
            continue
        for name in group_hosts(listing, group, set()):
            h = hosts.setdefault(name, InventoryEntry(name, [], {}))
            if group != "all" and group not in h.groups:
                h.groups.append(group)
    for h in hosts.values():
        h.groups.sort()
    return hosts
