"""Deterministic S-expression builder and balance checker for KiCad files."""

from __future__ import annotations

import uuid
from typing import Any, Sequence

_PCB_UUID_NAMESPACE = uuid.UUID("7f3d9a14-8e2c-4b61-9a55-3d4e1f8c2a01")


class Sym(str):
    """Marker string emitted as an unquoted S-expression atom/keyword."""


def fmt_num(value: float | int) -> Sym:
    """Format a number deterministically without -0.0 or trailing decimal zeros."""
    rounded = round(float(value), 4)
    if rounded == 0.0:
        return Sym("0")
    if rounded.is_integer():
        return Sym(str(int(rounded)))
    text = f"{rounded:.4f}".rstrip("0").rstrip(".")
    return Sym(text)


def det_uuid(project_name: str, key: str) -> str:
    """Derive a deterministic UUID string for a KiCad element."""
    return str(uuid.uuid5(_PCB_UUID_NAMESPACE, f"{project_name}:{key}"))


def _escape_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _format_atom(atom: Any) -> str:
    if isinstance(atom, Sym):
        return str(atom)
    if isinstance(atom, bool):
        return "yes" if atom else "no"
    if isinstance(atom, (int, float)):
        return str(fmt_num(atom))
    if isinstance(atom, str):
        return _escape_string(atom)
    raise TypeError(f"Unsupported S-expression atom type: {type(atom)!r}")


def _is_list(node: Any) -> bool:
    return isinstance(node, (list, tuple))


def _is_inline(node: Sequence[Any]) -> bool:
    if any(_is_list(item) for item in node):
        return False
    return True


def _render_node(node: Sequence[Any], indent: int = 0) -> str:
    if _is_inline(node):
        inner = " ".join(_format_atom(item) for item in node)
        return f"{'  ' * indent}({inner})"

    pad = "  " * indent
    # Keep header keyword and leading scalar tokens on the opening line
    header_parts: list[str] = []
    idx = 0
    while idx < len(node) and not _is_list(node[idx]):
        header_parts.append(_format_atom(node[idx]))
        idx += 1

    lines = [f"{pad}({' '.join(header_parts)}"]
    for item in node[idx:]:
        if _is_list(item):
            lines.append(_render_node(item, indent + 1))
        else:
            lines.append(f"{'  ' * (indent + 1)}{_format_atom(item)}")
    lines.append(f"{pad})")
    return "\n".join(lines)


def serialize_sexpr(node: Sequence[Any]) -> str:
    """Serialize an S-expression AST into deterministic, indented text."""
    if not _is_list(node):
        raise TypeError("Root S-expression node must be a list or tuple")
    return _render_node(node, indent=0) + "\n"


def verify_parentheses_balanced(text: str) -> bool:
    """Verify S-expression parentheses are balanced outside double-quoted strings."""
    depth = 0
    in_quotes = False
    escaped = False
    for ch in text:
        if in_quotes:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
            continue

        if ch == '"':
            in_quotes = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False

    return not in_quotes and depth == 0


def parse_sexpr(text: str) -> list[Any]:
    """Parse nested S-expression text into Python lists of string atoms.

    Supports Specctra DSN/SES files containing ``(string_quote ")`` or
    ``(string_quote ')`` without treating the single quote token as an
    unterminated string literal.
    """
    n = len(text)
    i = 0
    stack: list[list[Any]] = []
    root: list[Any] | None = None

    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue

        if ch == "(":
            if root is not None and not stack:
                raise ValueError("Multiple top-level S-expressions are not allowed")
            stack.append([])
            i += 1
            continue

        if ch == ")":
            if not stack:
                raise ValueError("Unbalanced closing parenthesis ')' in S-expression")
            completed = stack.pop()
            if stack:
                stack[-1].append(completed)
            else:
                root = completed
            i += 1
            continue

        if not stack:
            raise ValueError(f"Unexpected atom outside S-expression at offset {i}")

        # Specctra compatibility: (string_quote ") or (string_quote ')
        if (
            stack[-1]
            and stack[-1][-1] == "string_quote"
            and ch in ('"', "'")
            and (i + 1 >= n or text[i + 1].isspace() or text[i + 1] == ")")
        ):
            stack[-1].append(ch)
            i += 1
            continue

        if ch == '"':
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                cur = text[i]
                if cur == "\\":
                    if i + 1 >= n:
                        raise ValueError("Unterminated escape sequence in S-expression string")
                    nxt = text[i + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "r":
                        buf.append("\r")
                    elif nxt == "t":
                        buf.append("\t")
                    else:
                        buf.append(nxt)
                    i += 2
                    continue
                if cur == '"':
                    closed = True
                    i += 1
                    break
                buf.append(cur)
                i += 1
            if not closed:
                raise ValueError("Unterminated double-quoted string in S-expression")
            stack[-1].append("".join(buf))
            continue

        start = i
        while i < n and not text[i].isspace() and text[i] not in ("(", ")"):
            i += 1
        stack[-1].append(text[start:i])

    if stack:
        raise ValueError("Unbalanced opening parenthesis '(' in S-expression")
    if root is None:
        raise ValueError("Empty S-expression input")
    return root

