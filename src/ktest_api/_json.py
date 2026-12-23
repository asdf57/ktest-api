"""JSON helpers of the parsers. ktest-api gives back plain dicts and lists. A parser of command output
reads them with .get() and [], and turns a failed read into JSONError."""

import json
import math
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
    number, a bool or None, or if bytes are not UTF-8."""
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, bytes):
        try:
            return value.decode()
        except UnicodeDecodeError as e:
            raise InvalidValue(f"bytes that are not UTF-8: {value[:100]!r}") from e
    if isinstance(value, float) and not math.isfinite(value):
        raise InvalidValue(f"not a JSON number: {value!r}")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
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
    gives []. It skips the items that are not objects. Raises nothing."""
    found = dig(value, *path, default=[])
    return [v for v in found if isinstance(v, dict)] if isinstance(found, list) else []


def _at(raw: Any, what: str, path: tuple[str, ...], kind: type) -> Any:
    """Returns the value at a path of object keys in an API object, or kind() if a part of the path is
    missing or null. what names the object in the error. Raises JSONError if a part of the path is not an
    object, or the value is not of the kind."""
    value = raw
    for i, key in enumerate(path):
        if value is None:
            return kind()
        if not isinstance(value, dict):
            where = ".".join(path[:i]) or "the object"
            raise JSONError(f"{what}: {where} is not an object: {str(value)[:100]!r}")
        value = value.get(key)
    if value is None:
        return kind()
    if not isinstance(value, kind):
        where = ".".join(path) or "the object"
        raise JSONError(f"{what}: {where} is not a {kind.__name__}: {str(value)[:100]!r}")
    return value


def field_dict(raw: Any, what: str, *path: str) -> dict[str, Any]:
    """Returns the object at a path of keys in an API object, or {} if a part is missing or null. Raises
    JSONError if a part of the path, or the value, is not an object."""
    return _at(raw, what, path, dict)


def field_list(raw: Any, what: str, *path: str) -> list[dict[str, Any]]:
    """Returns the list of objects at a path of keys in an API object, or [] if a part is missing or null.
    Raises JSONError if a part of the path is not an object, the value is not a list, or an item is not
    an object."""
    found = _at(raw, what, path, list)
    for item in found:
        if not isinstance(item, dict):
            raise JSONError(f"{what}: an item of {'.'.join(path)} is not an object: {str(item)[:100]!r}")
    return found


def field_int(value: Any, what: str, name: str, default: int = 0) -> int:
    """Returns a count of an API object as an int, or default if the value is missing, null or "". name
    names the field in the error. Raises JSONError if the value is not a whole number."""
    if value is None or value == "":
        return default
    if isinstance(value, bool) or isinstance(value, float) and not value.is_integer():
        raise JSONError(f"{what}: {name} is not a whole number: {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError) as e:
        raise JSONError(f"{what}: {name} is not a whole number: {str(value)[:100]!r}") from e


def field_values(raw: Any, what: str, *path: str) -> list[Any]:
    """Returns the list at a path of keys in an API object, or [] if a part is missing or null. Raises
    JSONError if a part of the path is not an object, or the value is not a list."""
    return _at(raw, what, path, list)


def json_object(raw: Any, what: str) -> dict[str, Any]:
    """Returns raw if it is a JSON object (a dict). what names the source in the error. Raises JSONError if raw is
    not an object, for example None or a str."""
    if not isinstance(raw, dict):
        raise JSONError(f"{what}: the data is not a JSON object: {str(raw)[:100]!r}")
    return raw


def api_object(raw: Any, kind: str) -> tuple[dict[str, Any], str]:
    """Returns the API object and its name for an error message, for example "Pod demo/a". kind is the
    kind if the object does not tell it. Raises JSONError if raw is not an object, or has no metadata.name
    (each API object has a name)."""
    kind = str(dig(raw, "kind", default=kind))
    namespace = dig(raw, "metadata", "namespace", default="")
    name = dig(raw, "metadata", "name", default="?")
    what = f"{kind} {namespace}/{name}" if namespace else f"{kind} {name}"
    if not isinstance(raw, dict):
        raise JSONError(f"{kind}: the API object is not a JSON object: {str(raw)[:100]!r}")
    if not isinstance(dig(raw, "metadata", "name"), str) or not name:
        raise JSONError(f"{kind}: the API object has no metadata.name: {str(raw)[:100]!r}")
    return raw, what
