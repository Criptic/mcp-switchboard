"""Conservative pre-validation of ``call_tool`` arguments against a tool's cached inputSchema.

Agents often get a tool's arguments slightly wrong (``model`` where the schema requires
``model_or_family``, a flat object where a ``spec`` wrapper is required). Checking that before
the upstream is started saves a cold start and gives the agent a short, actionable error with a
compact signature of the expected arguments instead of a stack trace from the upstream.

Deliberately conservative: an argument set is rejected only for problems the upstream would
reject as well:

- a missing key listed in the schema's top-level ``required``;
- an unknown top-level key when the schema says ``additionalProperties: false`` (and does not
  compose its properties from ``allOf``/``anyOf``/``oneOf``/``$ref``/...), or when it is a close
  match of a missing required key (reported with that key; the missing key rejects it anyway);
- a top-level value of a clearly wrong JSON type (lax, like pydantic/FastMCP: numeric strings
  pass as numbers, ``"true"`` as a boolean, a JSON-encoded string as an object/array, ``null``
  passes always);
- a string not in a top-level property's string ``enum``.

Property schemas that use ``$ref``/``oneOf``/``anyOf``/``allOf``/``not``/``if`` are skipped, and so
is everything nested below the top level. Schema problems never reject a call (the check is
skipped). Type and enum checks run through the ``jsonschema`` package with a lax type checker.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any

import jsonschema
import jsonschema.validators

from .suggest import similarity

logger = logging.getLogger(__name__)

MAX_SIGNATURE_FIELDS = 20
MAX_ENUM_SHOWN = 5
MAX_NESTED_SHOWN = 6
CLOSE_MATCH = 0.55  # suggest.similarity of an unknown key to a missing required key
_COMPOSED = ("$ref", "oneOf", "anyOf", "allOf", "not", "if", "then", "else", "$dynamicRef")
_OPEN_ROOT = (*_COMPOSED, "patternProperties", "unevaluatedProperties", "dependentSchemas", "propertyNames")
_NUMBER = re.compile(r"^\s*[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?\s*$")
_BOOL_WORDS = frozenset({"true", "false", "0", "1", "yes", "no", "on", "off", "t", "f", "y", "n"})


def _json_container(value: object, kind: type) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return isinstance(json.loads(value), kind)
    except ValueError:
        return False


def _lax_number(_checker: object, value: object) -> bool:
    return isinstance(value, int | float) or (isinstance(value, str) and bool(_NUMBER.match(value)))


def _lax_boolean(_checker: object, value: object) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, int | float):
        return value in (0, 1)
    return isinstance(value, str) and value.strip().lower() in _BOOL_WORDS


def _lax_string(_checker: object, value: object) -> bool:
    return isinstance(value, str) or (isinstance(value, int | float) and not isinstance(value, bool))


def _lax_object(_checker: object, value: object) -> bool:
    return isinstance(value, dict) or _json_container(value, dict)


def _lax_array(_checker: object, value: object) -> bool:
    return isinstance(value, list | tuple) or _json_container(value, list)


_BASE = jsonschema.validators.Draft202012Validator
_LAX_TYPES = _BASE.TYPE_CHECKER.redefine_many(
    {
        "integer": _lax_number,
        "number": _lax_number,
        "boolean": _lax_boolean,
        "string": _lax_string,
        "object": _lax_object,
        "array": _lax_array,
    }
)
_LaxValidator = jsonschema.validators.extend(_BASE, type_checker=_LAX_TYPES)


def _plain(schema: object) -> bool:
    """A property schema simple enough to judge (no composition or references)."""
    return isinstance(schema, Mapping) and not any(key in schema for key in _COMPOSED)


def _property_problem(name: str, value: object, schema: Mapping[str, Any]) -> str | None:
    """Why ``value`` is clearly wrong for a plain property schema (type or string enum), else None."""
    if value is None:
        return None
    subset = {k: schema[k] for k in ("type", "enum") if k in schema}
    enum = subset.get("enum")
    if enum is not None and not (isinstance(enum, list) and enum and all(isinstance(e, str) for e in enum)):
        subset.pop("enum")  # only string enums are compared (numbers may be sent as strings)
    if "enum" in subset and not isinstance(value, str):
        subset.pop("enum")
    if not subset:
        return None
    errors = list(_LaxValidator(subset).iter_errors(value))
    for error in errors:
        if error.validator == "type":
            kind = schema.get("type")
            expected = " or ".join(map(str, kind)) if isinstance(kind, list) else str(kind)
            return f"{name!r} must be {expected}, got {_json_type(value)}"
        if error.validator == "enum":
            return f"{name!r} must be one of {_enum_label(subset['enum'])}, got {_short(value)}"
    return None


def check_arguments(schema: object, arguments: Mapping[str, Any] | None) -> list[str] | None:
    """Problems with ``arguments`` for a tool's ``inputSchema`` (None or [] = nothing to object to).

    Never raises: a schema it cannot understand yields None.
    """
    try:
        return _check(schema, dict(arguments or {}))
    except Exception:  # a broken schema must never block a call
        logger.debug("could not pre-validate arguments", exc_info=True)
        return None


def _check(schema: object, args: dict[str, Any]) -> list[str] | None:
    if not isinstance(schema, Mapping):
        return None
    properties = schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    required = schema.get("required")
    required = [r for r in required if isinstance(r, str)] if isinstance(required, list) else []
    missing = [key for key in required if key not in args]
    unknown = [key for key in args if key not in properties] if properties or "properties" in schema else []
    closed = schema.get("additionalProperties") is False and not any(key in schema for key in _OPEN_ROOT)
    problems: list[str] = []
    if missing:
        problems.append("missing required " + ", ".join(repr(key) for key in missing))
    rejected: list[str] = []
    for key in unknown:
        close = max(missing, key=lambda m: similarity(key, m), default=None)
        if close is not None and similarity(key, close) >= CLOSE_MATCH:
            rejected.append(f"{key!r} (did you mean {close!r}?)")
        elif closed:
            rejected.append(repr(key))
    if rejected:
        problems.append("unexpected " + ", ".join(rejected))
    for key, value in args.items():
        prop = properties.get(key)
        if _plain(prop) and (problem := _property_problem(key, value, prop)):
            problems.append(problem)
    return problems


# --------------------------------------------------------------------------- signature


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list | tuple):
        return "array"
    return "object" if isinstance(value, dict) else type(value).__name__


def _short(value: object, limit: int = 40) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _enum_label(values: list[Any]) -> str:
    shown = "|".join(_short(v, 24) for v in values[:MAX_ENUM_SHOWN])
    return shown + ("|…" if len(values) > MAX_ENUM_SHOWN else "")


def _type_label(schema: object) -> str:
    """A compact type: ``string``, ``integer|null``, ``array of string``, ``object {a, b}``, ``"x"|"y"``."""
    if not isinstance(schema, Mapping):
        return "any"
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return _enum_label(schema["enum"])
    if "const" in schema:
        return _short(schema["const"])
    for key in ("anyOf", "oneOf"):
        if isinstance(schema.get(key), list):
            labels = list(dict.fromkeys(_type_label(s) for s in schema[key]))
            return "|".join(labels) if labels else "any"
    if "$ref" in schema:
        return "object"
    kind = schema.get("type")
    if isinstance(kind, list):
        return "|".join(str(k) for k in kind) or "any"
    if kind == "array":
        items = schema.get("items")
        return f"array of {_type_label(items)}" if isinstance(items, Mapping) and items else "array"
    if kind == "object" or (kind is None and isinstance(schema.get("properties"), Mapping)):
        nested = schema.get("required")
        if isinstance(nested, list) and nested:
            names = [str(n) for n in nested[:MAX_NESTED_SHOWN]]
            more = ", …" if len(nested) > MAX_NESTED_SHOWN else ""
            return f"object {{{', '.join(names)}{more}}}"  # its required keys
        return "object"
    return str(kind) if kind else "any"


def signature(schema: object) -> str:
    """One line per top-level property: ``name: type (required)``; required ones first."""
    if not isinstance(schema, Mapping):
        return "  (no schema)"
    properties = schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    required = [r for r in schema.get("required") or [] if isinstance(r, str)]
    names = [n for n in required if n in properties] + [n for n in properties if n not in required]
    lines = [
        f"  {name}: {_type_label(properties[name])}{' (required)' if name in required else ''}"
        for name in names[:MAX_SIGNATURE_FIELDS]
    ]
    lines += [f"  {name}: any (required)" for name in required if name not in properties]
    if len(names) > MAX_SIGNATURE_FIELDS:
        lines.append(f"  … {len(names) - MAX_SIGNATURE_FIELDS} more (describe_tools shows all)")
    if schema.get("additionalProperties") is False:
        lines.append("  (no other keys allowed)")
    return "\n".join(lines) if lines else "  (no arguments)"


def invalid_arguments_message(server: str, tool: str, problems: list[str], schema: object) -> str:
    """The error text (without the ``switchboard: `` prefix) for rejected arguments."""
    return f"invalid arguments for {server}.{tool}: {'; '.join(problems)}. Expected:\n{signature(schema)}"
