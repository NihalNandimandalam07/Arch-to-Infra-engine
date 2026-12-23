"""Writes JSON-like values as Terraform (HCL) expressions, already in `terraform fmt` layout.

Used by the Assembly tool. Two placeholders from the generation tools become expressions:

    {"$ref": {"call": "vpc_main", "output": "subnet_ids", "key": "subnet_app_a"}}
        -> module.vpc_main.subnet_ids["subnet_app_a"]
    {"$var": {"name": "certificate_arn", ...}}
        -> var.certificate_arn

Every other string is a literal: quotes, backslashes, newlines and template sequences (${ and
%{) are escaped, so text that came from a diagram can never become Terraform code.

Layout follows `terraform fmt`: consecutive one-line attributes have their `=` aligned; a
multi-line value (an object, or a long list) ends the run.
"""

from __future__ import annotations

import json
import re
from typing import Any

INDENT = "  "
MAX_INLINE = 100  # a list longer than this on one line is written one item per line

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_KEYWORDS = {"true", "false", "null", "for", "in", "if", "endif", "else", "endfor"}


class HCLError(ValueError):
    """A value that can't be written as HCL."""


def string(value: str) -> str:
    """A quoted HCL string literal."""
    out = []
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    # A literal "${" or "%{" would start an interpolation or directive: double the sigil.
    return '"' + "".join(out).replace("${", "$${").replace("%{", "%%{") + '"'


def is_identifier(name: str) -> bool:
    return bool(_IDENTIFIER.match(name)) and name not in _KEYWORDS


def key(name: str) -> str:
    """An object key: bare when it is a plain name, quoted otherwise."""
    if not isinstance(name, str):
        raise HCLError(f"object keys must be strings, got {name!r}")
    return name if is_identifier(name) else string(name)


def ref(spec: dict[str, Any]) -> str:
    for part in ("call", "output"):
        if not is_identifier(str(spec.get(part, ""))):
            raise HCLError(f"bad reference {spec!r}: {part} must be a Terraform name")
    expr = f"module.{spec['call']}.{spec['output']}"
    if "key" in spec:
        k = spec["key"]
        if isinstance(k, bool) or not isinstance(k, int | str):
            raise HCLError(f"bad reference key {k!r}")
        expr += f"[{k}]" if isinstance(k, int) else f"[{string(k)}]"
    return expr


def var(spec: dict[str, Any]) -> str:
    name = str(spec.get("name", ""))
    if not is_identifier(name):
        raise HCLError(f"bad variable name {name!r}")
    return f"var.{name}"


def _placeholder(value: Any) -> str | None:
    if isinstance(value, dict) and len(value) == 1:
        if "$ref" in value:
            return ref(value["$ref"])
        if "$var" in value:
            return var(value["$var"])
    return None


def _scalar(value: Any) -> str | None:
    """One-line form of a value, or None if it needs several lines."""
    if (expr := _placeholder(value)) is not None:
        return expr
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise HCLError(f"{value} has no HCL form")
        return str(int(value)) if value.is_integer() else json.dumps(value)
    if isinstance(value, str):
        return string(value)
    if isinstance(value, dict) and not value:
        return "{}"
    if isinstance(value, list | tuple):
        if not value:
            return "[]"
        items = [_scalar(v) for v in value]
        if any(i is None for i in items):
            return None
        line = "[" + ", ".join(items) + "]"  # type: ignore[arg-type]
        return line if len(line) <= MAX_INLINE or len(items) == 1 else None
    if isinstance(value, dict):
        return None
    raise HCLError(f"can't write {type(value).__name__} as HCL")


def value_lines(value: Any, level: int) -> list[str]:
    """A value as lines. The first line has no indent (it follows `name = `)."""
    if (one := _scalar(value)) is not None:
        return [one]
    pad = INDENT * (level + 1)
    if isinstance(value, dict):
        body = attributes([(key(k), v) for k, v in value.items()], level + 1)
        return ["{", *body, INDENT * level + "}"]
    lines = ["["]
    for item in value:
        item_lines = value_lines(item, level + 1)
        lines.append(pad + item_lines[0])
        lines.extend(item_lines[1:])
        lines[-1] += ","
    lines.append(INDENT * level + "]")
    return lines


def attributes(items: list[tuple[str, Any]], level: int) -> list[str]:
    """`name = value` lines at an indent level, aligned the way `terraform fmt` aligns them."""
    pad = INDENT * level
    rendered = [(name, value_lines(v, level)) for name, v in items]
    out: list[str] = []
    run: list[tuple[str, str]] = []

    def flush() -> None:
        width = max((len(n) for n, _ in run), default=0)
        out.extend(f"{pad}{n.ljust(width)} = {v}" for n, v in run)
        run.clear()

    for name, lines in rendered:
        if len(lines) == 1:
            run.append((name, lines[0]))
            continue
        flush()
        out.append(f"{pad}{name} = {lines[0]}")
        out.extend(lines[1:])
    flush()
    return out
