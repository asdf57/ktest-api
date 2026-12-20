"""Typed JSON without Any. ktest-api gives back a Json: a dict with typed reads along a path, which
you can chain. ktest-api takes a JSONInput: any JSON-shaped data. The get_* functions below follow a
path of keys and list indexes, and return the declared type. If the path is missing, they raise
JSONError with the path. With a default, a missing key gives the default. A value of the wrong type
always raises JSONError.

    pod.raw.str("metadata", "name")
    pod.raw.objs("status", "containerStatuses")
    node.inventory.hostvars.int("ansible_port", default=22)
"""

import builtins
import json
from collections.abc import Mapping, Sequence
from typing import TypeAlias, TypeVar, overload

from ._current import Error

D = TypeVar("D")

# ktest-api gives back plain JSON. It takes any JSON-shaped data. Mapping and Sequence are
# covariant, so a dict[str, dict[str, str]] is accepted where JSON is expected.
JSONValue: TypeAlias = None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]
JSON: TypeAlias = dict[str, JSONValue]
JSONInput: TypeAlias = None | bool | int | float | str | Sequence["JSONInput"] | Mapping[str, "JSONInput"]
Key: TypeAlias = str | int


class JSONError(Error, LookupError):
    """A text is not JSON, a JSON path is missing, or a path holds a type other than the type that the
    caller asks for."""


class _Missing:
    pass


_MISSING = _Missing()


def loads(text: str) -> JSONValue:
    """json.loads with a type: the parsed value, checked as a JSONValue. No Any comes out.

    Raises JSONError if the text is not JSON."""
    try:
        return _checked(json.loads(text))
    except ValueError as e:
        raise JSONError(f"not JSON ({e}): {text[:200]!r}") from e


def _checked(value: object) -> JSONValue:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [_checked(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _checked(v) for k, v in value.items()}
    raise TypeError(f"not JSON: {type(value).__name__}")


def plain(value: JSONInput) -> JSONValue:
    """Returns JSON-shaped input as plain JSON: mappings as dicts, sequences (not strings) as lists."""
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, bytes, bool, int, float)):
        return value if not isinstance(value, bytes) else value.decode()
    return [plain(v) for v in value]


def _where(path: tuple[Key, ...]) -> str:
    return "".join(f"[{k!r}]" for k in path) or "the value"


def _walk(value: JSONValue, path: tuple[Key, ...]) -> JSONValue | _Missing:
    for i, key in enumerate(path):
        if isinstance(key, str) and isinstance(value, dict):
            if key not in value:
                return _MISSING
            value = value[key]
        elif isinstance(key, int) and isinstance(value, list):
            if not -len(value) <= key < len(value):
                return _MISSING
            value = value[key]
        else:
            kind = "an object" if isinstance(key, str) else "a list"
            raise JSONError(f"{_where(path[:i])} is not {kind}: {_kind(value)}")
    return value


def _kind(value: JSONValue) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a bool"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    return "a list" if isinstance(value, list) else "an object"


def get(value: JSONValue, *path: Key) -> JSONValue:
    """The value at the path. Raises JSONError if it is missing."""
    found = _walk(value, path)
    if isinstance(found, _Missing):
        raise JSONError(f"{_where(path)} is missing")
    return found


def has(value: JSONValue, *path: Key) -> bool:
    """True if the path exists. A null value counts as present."""
    try:
        return not isinstance(_walk(value, path), _Missing)
    except JSONError:
        return False


def _found(value: JSONValue, path: tuple[Key, ...], default: object) -> JSONValue | _Missing:
    found = _walk(value, path)
    if isinstance(found, _Missing) and isinstance(default, _Missing):
        raise JSONError(f"{_where(path)} is missing")
    return found


def _wrong(path: tuple[Key, ...], want: str, found: JSONValue) -> JSONError:
    return JSONError(f"{_where(path)} is {_kind(found)}, not {want}")


@overload
def get_str(value: JSONValue, *path: Key) -> str: ...


@overload
def get_str(value: JSONValue, *path: Key, default: D) -> str | D: ...


def get_str(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    found = _found(value, path, default)
    if isinstance(found, _Missing):
        return default
    if not isinstance(found, str):
        raise _wrong(path, "a string", found)
    return found


@overload
def get_int(value: JSONValue, *path: Key) -> int: ...


@overload
def get_int(value: JSONValue, *path: Key, default: D) -> int | D: ...


def get_int(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    """An integer. A float with an integral value counts, because JSON does not make a difference
    between them."""
    found = _found(value, path, default)
    if isinstance(found, _Missing):
        return default
    if isinstance(found, float) and found.is_integer():
        return int(found)
    if not isinstance(found, int) or isinstance(found, bool):
        raise _wrong(path, "an integer", found)
    return found


@overload
def get_float(value: JSONValue, *path: Key) -> float: ...


@overload
def get_float(value: JSONValue, *path: Key, default: D) -> float | D: ...


def get_float(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    found = _found(value, path, default)
    if isinstance(found, _Missing):
        return default
    if not isinstance(found, (int, float)) or isinstance(found, bool):
        raise _wrong(path, "a number", found)
    return float(found)


@overload
def get_bool(value: JSONValue, *path: Key) -> bool: ...


@overload
def get_bool(value: JSONValue, *path: Key, default: D) -> bool | D: ...


def get_bool(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    found = _found(value, path, default)
    if isinstance(found, _Missing):
        return default
    if not isinstance(found, bool):
        raise _wrong(path, "a bool", found)
    return found


@overload
def get_list(value: JSONValue, *path: Key) -> list[JSONValue]: ...


@overload
def get_list(value: JSONValue, *path: Key, default: D) -> list[JSONValue] | D: ...


def get_list(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    """A list. Null counts as missing: for an empty list, Kubernetes gives no key or null."""
    found = _found(value, path, default)
    if isinstance(found, _Missing) or found is None and not isinstance(default, _Missing):
        return default
    if not isinstance(found, list):
        raise _wrong(path, "a list", found)
    return found


@overload
def get_dict(value: JSONValue, *path: Key) -> JSON: ...


@overload
def get_dict(value: JSONValue, *path: Key, default: D) -> JSON | D: ...


def get_dict(value: JSONValue, *path: Key, default: object = _MISSING) -> object:
    """An object. Null counts as missing."""
    found = _found(value, path, default)
    if isinstance(found, _Missing) or found is None and not isinstance(default, _Missing):
        return default
    if not isinstance(found, dict):
        raise _wrong(path, "an object", found)
    return found


class Json(dict[str, JSONValue]):
    """A JSON object that ktest-api gives back (a Kubernetes object, the JSON output of a command,
    inventory vars, a sampler summary). It has typed reads along a path of keys and list indexes.
    You can chain the reads:

        pod.raw.str("spec", "nodeName", default=None)
        node.run("crictl pods -o json").json().objs("items")[0].str("metadata", "name")

    It is also a dict: .get, in, iteration and JSON encoding work. A missing path raises JSONError
    with the path, unless a default is given. A value of a different type always raises JSONError."""

    @overload
    def str(self, *path: Key) -> builtins.str: ...

    @overload
    def str(self, *path: Key, default: D) -> builtins.str | D: ...

    def str(self, *path: Key, default: object = _MISSING) -> object:
        return get_str(self, *path, default=default)

    @overload
    def int(self, *path: Key) -> builtins.int: ...

    @overload
    def int(self, *path: Key, default: D) -> builtins.int | D: ...

    def int(self, *path: Key, default: object = _MISSING) -> object:
        return get_int(self, *path, default=default)

    @overload
    def float(self, *path: Key) -> builtins.float: ...

    @overload
    def float(self, *path: Key, default: D) -> builtins.float | D: ...

    def float(self, *path: Key, default: object = _MISSING) -> object:
        return get_float(self, *path, default=default)

    @overload
    def bool(self, *path: Key) -> builtins.bool: ...

    @overload
    def bool(self, *path: Key, default: D) -> builtins.bool | D: ...

    def bool(self, *path: Key, default: object = _MISSING) -> object:
        return get_bool(self, *path, default=default)

    @overload
    def list(self, *path: Key) -> builtins.list[JSONValue]: ...

    @overload
    def list(self, *path: Key, default: D) -> builtins.list[JSONValue] | D: ...

    def list(self, *path: Key, default: object = _MISSING) -> object:
        """A list of any JSON values. For a list of objects, use objs()."""
        return get_list(self, *path, default=default)

    def strs(self, *path: Key) -> "builtins.list[builtins.str]":
        """A list of strings. A missing path or null gives an empty list."""
        return [get_str(item) for item in get_list(self, *path, default=[])]

    def obj(self, *path: Key) -> "Json":
        """An object. A missing path or null gives an empty object."""
        return Json(get_dict(self, *path, default={}))

    def objs(self, *path: Key) -> "builtins.list[Json]":
        """A list of objects. A missing path or null gives an empty list."""
        return [Json(get_dict(item)) for item in get_list(self, *path, default=[])]

    def has(self, *path: Key) -> builtins.bool:
        """True if the path exists. A null value counts as present."""
        return has(self, *path)

    def at(self, *path: Key) -> JSONValue:
        """The raw value at the path, of any type. Raises JSONError if it is missing."""
        return get(self, *path)
