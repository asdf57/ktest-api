"""Ansible plays on the hosts of an inventory."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import TYPE_CHECKING

from .engine.ansible import AnsibleError, Runner
from .engine.proc import background
from ._json import JSON, JSONInput, plain
from ._util import abs_path, name_of

if TYPE_CHECKING:
    from .node import Node

log = logging.getLogger("ktest_api")


def _optional_name(node: "Node | str | None") -> str | None:
    if not node:
        return None
    return name_of(node)


def _plain_map(m: Mapping[str, JSONInput] | None) -> JSON | None:
    """Returns a mapping of JSON-shaped values as a dict of plain JSON values."""
    if m is None:
        return None
    return {str(k): plain(v) for k, v in m.items()}


class Ansible:
    """Ansible plays on the hosts of an inventory, with ansible-playbook. Each output line goes to the log
    ("ansible| ...").

    inventory: the Ansible inventory file.
    project_dir: the directory of the plays. A relative play path is relative to it. Default: the
        directory of the inventory."""

    def __init__(self, inventory: str, *, project_dir: str | None = None) -> None:
        path = abs_path(inventory)
        self._runner = Runner(path, abs_path(project_dir) if project_dir else os.path.dirname(path))
        self._ctx = background()

    def play(
        self,
        play: str,
        limit: "Node | str | None" = None,
        vars: Mapping[str, JSONInput] | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        """Run an Ansible play. A relative path is relative to project_dir. A play has no undo: to
        undo a play, run a play that undoes it.

        Raises AnsibleError if ansible-playbook is not found, if the play does not exist, or if it fails."""
        self._runner.available()
        path = self._runner.resolve(play)
        if not os.path.exists(path):
            raise AnsibleError(f"play {play}: {path} does not exist")
        self._runner.play(self._ctx, play, _optional_name(limit) or "", _plain_map(vars), dict(env) if env else None)
