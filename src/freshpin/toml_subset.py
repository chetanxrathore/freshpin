"""A small TOML reader for freshpin's own settings, for Python 3.9 and 3.10.

Python 3.11+ has :mod:`tomllib`, which is always preferred (see :func:`loads`). Without
it, this reader understands the part of TOML that freshpin's settings use:

* tables (``[tool.freshpin]``, ``[ecosystems.npm]``, dotted and quoted names)
* ``key = value`` with bare, quoted or dotted keys
* basic and literal strings (``"..."`` with escapes, ``'...'``), integers, floats,
  booleans, and arrays of those, which may span lines and end with a comma
* comments and blank lines

Anything else (multi-line strings, inline tables, dates, arrays of tables) raises
:class:`TOMLError` *only inside the tables that are read*. ``pyproject.toml`` files use
every TOML feature, so :func:`loads` accepts a ``tables`` prefix and skips the rest.
"""

from __future__ import annotations

import re
from typing import Any

try:  # pragma: no cover - depends on the Python version
    import tomllib as _tomllib  # type: ignore[import-not-found,unused-ignore]
except ImportError:  # pragma: no cover
    _tomllib = None


class TOMLError(ValueError):
    """The text is not TOML that this reader understands."""


_HEADER_RE = re.compile(r"^\s*(\[\[?)\s*(.+?)\s*(\]\]?)\s*(?:#.*)?$")
_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
_NUMBER_RE = re.compile(r"[+-]?(?:0|[1-9](?:_?\d)*)(?:\.\d(?:_?\d)*)?(?:[eE][+-]?\d+)?")


def loads(text: str, *, tables: str | None = None, prefer_stdlib: bool = True) -> dict[str, Any]:
    """Parse ``text``. With ``tables="tool.freshpin"``, only that table and its sub-tables
    are read, and the result is rooted there (``{}`` when the table is absent)."""
    if prefer_stdlib and _tomllib is not None:
        try:
            data: dict[str, Any] = _tomllib.loads(text)
        except _tomllib.TOMLDecodeError as exc:
            raise TOMLError(str(exc)) from None
        return _descend(data, tables)
    return _Reader(text, tables).read()


def _descend(data: dict[str, Any], tables: str | None) -> dict[str, Any]:
    if not tables:
        return data
    node: Any = data
    for part in tables.split("."):
        node = node.get(part) if isinstance(node, dict) else None
        if node is None:
            return {}
    if not isinstance(node, dict):
        raise TOMLError(f"{tables} is not a table")
    return node


def split_dotted(text: str) -> list[str]:
    """``tool."freshpin".x`` -> ``["tool", "freshpin", "x"]``."""
    parts: list[str] = []
    rest = text.strip()
    while rest:
        if rest[0] in "\"'":
            value, rest = _string(rest)
            parts.append(value)
        else:
            match = _BARE_KEY_RE.match(rest)
            if not match:
                raise TOMLError(f"invalid key: {text!r}")
            parts.append(match.group(0))
            rest = rest[match.end() :]
        rest = rest.lstrip()
        if rest.startswith("."):
            rest = rest[1:].lstrip()
            if not rest:
                raise TOMLError(f"invalid key: {text!r}")
        elif rest:
            raise TOMLError(f"invalid key: {text!r}")
    return parts


def _string(text: str) -> tuple[str, str]:
    """Read a basic or literal string at the start of ``text``; returns (value, rest)."""
    quote = text[0]
    if text.startswith(quote * 3):
        raise TOMLError("multi-line strings are not supported here")
    if quote == "'":
        end = text.find("'", 1)
        if end < 0:
            raise TOMLError("unterminated string")
        return text[1:end], text[end + 1 :]
    out: list[str] = []
    i = 1
    while i < len(text):
        ch = text[i]
        if ch == '"':
            return "".join(out), text[i + 1 :]
        if ch == "\\":
            code = text[i + 1 : i + 2]
            if code in _ESCAPES:
                out.append(_ESCAPES[code])
                i += 2
                continue
            if code in ("u", "U"):
                width = 4 if code == "u" else 8
                digits = text[i + 2 : i + 2 + width]
                if len(digits) != width or not all(c in "0123456789abcdefABCDEF" for c in digits):
                    raise TOMLError("invalid unicode escape")
                out.append(chr(int(digits, 16)))
                i += 2 + width
                continue
            raise TOMLError(f"invalid escape \\{code}")
        out.append(ch)
        i += 1
    raise TOMLError("unterminated string")


class _Reader:
    def __init__(self, text: str, tables: str | None) -> None:
        # Only \n (or \r\n) ends a TOML line; str.splitlines() would also split strings
        # that contain U+0085 or U+2028, which TOML allows.
        self.lines = text.replace("\r\n", "\n").split("\n")
        self.prefix = split_dotted(tables) if tables else []
        self.root: dict[str, Any] = {}

    def read(self) -> dict[str, Any]:
        current: dict[str, Any] | None = self.root if not self.prefix else None
        i = 0
        in_multiline = ""  # skip multi-line strings outside the tables we read
        while i < len(self.lines):
            line = self.lines[i]
            i += 1
            if in_multiline:
                if line.count(in_multiline) % 2 == 1:
                    in_multiline = ""
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            header = _HEADER_RE.match(line) if stripped.startswith("[") else None
            if header:  # array continuation lines never get here: values consume them
                current = self._enter(header.group(1), header.group(2), header.group(3))
                continue
            if current is None:  # outside the wanted tables: skip, tracking long strings
                for marker in ('"""', "'''"):
                    if line.count(marker) % 2 == 1:
                        in_multiline = marker
                continue
            key_text, sep, value_text = _split_key(stripped)
            if not sep:
                raise TOMLError(f"line {i}: expected key = value")
            while _open_brackets(value_text) > 0:  # an array that continues on later lines
                if i >= len(self.lines):
                    raise TOMLError(f"line {i}: unterminated array")
                value_text += "\n" + self.lines[i]
                i += 1
            value, rest = self._value(value_text.strip())
            rest = rest.strip()
            if rest and not rest.startswith("#"):
                raise TOMLError(f"line {i}: unexpected text after the value: {rest!r}")
            self._assign(current, split_dotted(key_text), value, i)
        return self.root

    def _enter(self, open_: str, name: str, close: str) -> dict[str, Any] | None:
        if len(open_) != len(close):
            raise TOMLError(f"invalid table header {open_}{name}{close}")
        parts = split_dotted(name)
        if parts[: len(self.prefix)] != self.prefix:
            return None
        if open_ == "[[":
            raise TOMLError("arrays of tables are not supported in freshpin's settings")
        node = self.root
        for part in parts[len(self.prefix) :]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise TOMLError(f"[{name}] redefines a value")
            node = child
        return node

    def _assign(self, table: dict[str, Any], keys: list[str], value: Any, line: int) -> None:
        node = table
        for part in keys[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise TOMLError(f"line {line}: {'.'.join(keys)} redefines a value")
            node = child
        if keys[-1] in node:
            raise TOMLError(f"line {line}: {'.'.join(keys)} is defined twice")
        node[keys[-1]] = value

    def _value(self, text: str) -> tuple[Any, str]:
        if not text:
            raise TOMLError("missing value")
        if text[0] in "\"'":
            return _string(text)
        if text[0] == "[":
            return self._array(text)
        if text[0] == "{":
            raise TOMLError("inline tables are not supported in freshpin's settings")
        for word, value in (("true", True), ("false", False)):
            if text.startswith(word) and not text[len(word) : len(word) + 1].isalnum():
                return value, text[len(word) :]
        match = _NUMBER_RE.match(text)
        if match and not text[match.end() : match.end() + 1].isalnum():
            raw = match.group(0).replace("_", "")
            return (float(raw) if any(c in raw for c in ".eE") else int(raw)), text[match.end() :]
        raise TOMLError(f"unsupported value: {text.split()[0]!r}")

    def _array(self, text: str) -> tuple[list[Any], str]:
        items: list[Any] = []
        rest = text[1:]
        while True:
            rest = _skip_space_and_comments(rest)
            if not rest:
                raise TOMLError("unterminated array")
            if rest[0] == "]":
                return items, rest[1:]
            item, rest = self._value(rest)
            items.append(item)
            rest = _skip_space_and_comments(rest)
            if rest.startswith(","):
                rest = rest[1:]
            elif not rest.startswith("]"):
                raise TOMLError("expected , or ] in an array")


def _split_key(line: str) -> tuple[str, str, str]:
    """``key = value`` -> (key, "=", value), respecting quoted keys."""
    i = 0
    while i < len(line):
        ch = line[i]
        if ch in "\"'":
            _, rest = _string(line[i:])
            i = len(line) - len(rest)
            continue
        if ch == "=":
            return line[:i].strip(), "=", line[i + 1 :]
        i += 1
    return line, "", ""


def _open_brackets(text: str) -> int:
    depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in "\"'":
            try:
                _, rest = _string(text[i:])
            except TOMLError:
                return depth
            i = len(text) - len(rest)
            continue
        if ch == "#":
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            continue
        depth += {"[": 1, "]": -1}.get(ch, 0)
        i += 1
    return depth


def _skip_space_and_comments(text: str) -> str:
    while True:
        text = text.lstrip()
        if text.startswith("#"):
            end = text.find("\n")
            text = "" if end < 0 else text[end + 1 :]
            continue
        return text
