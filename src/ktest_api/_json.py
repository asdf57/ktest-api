"""JSON helpers of the parsers. ktest-api gives back plain dicts and lists. A parser of command output
reads them with .get() and [], and turns a failed read into JSONError."""

import json
from collections.abc import Iterable, Mapping
from typing import Any

from .errors import InvalidValue, JSONError


def loads(text: str, what: str = "the text") -> Any:
    """Returns the JSON value in the text (json.loads). what names the text in the error. Raises
    JSONError if the text is not JSON."""
    try:
        return json.loads(text)
    except ValueError as e:
        raise JSONError(f"{what}: the output is not JSON ({e}): {text[:200]!r}") from e


def loads_dict(text: str, what: str) -> dict[str, Any]:
    """Returns the JSON object in the text. Raises JSONError if the text is not JSON or not an object."""
    value = loads(text, what)
    if not isinstance(value, dict):
        raise JSONError(f"{what}: not a JSON object: {text[:200]!r}")
    return value


def loads_list(text: str, what: str) -> list[dict[str, Any]]:
    """Returns the list of JSON objects in the text. Empty text gives []. Raises JSONError if the text is
    not JSON or not a list of objects."""
    value = loads(text or "[]", what)
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise JSONError(f"{what}: not a JSON list of objects: {text[:200]!r}")
    return value


def plain(value: Any) -> Any:
    """Returns JSON-shaped input of the caller as plain JSON: mappings as dicts, sequences (not strings) as
    lists, bytes as str. Raises InvalidValue if a value is not a mapping, a sequence, a str, bytes, a
    number, a bool or None."""
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, bytes, bool, int, float)):
        return value if not isinstance(value, bytes) else value.decode()
    if not isinstance(value, Iterable):
        raise InvalidValue(f"not a JSON value: {value!r}")
    return [plain(v) for v in value]


def dig(value: Any, *path: str | int, default: Any = None) -> Any:
    """Returns the value at a path of keys and list indexes, or default if a part of the path is missing,
    null, or of another type. For the parsers of ktest-api only. Raises nothing."""
    for key in path:
        if isinstance(key, str) and isinstance(value, dict) and value.get(key) is not None:
            value = value[key]
        elif isinstance(key, int) and isinstance(value, list) and -len(value) <= key < len(value):
            value = value[key]
        else:
            return default
    return value


def items(value: Any, *path: str | int) -> list[dict[str, Any]]:
    """Returns the objects of the list at the path. A missing path, null or a value that is not a list
    gives []. Items that are not objects are left out. Raises nothing."""
    found = dig(value, *path, default=[])
    return [v for v in found if isinstance(v, dict)] if isinstance(found, list) else []
