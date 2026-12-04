# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Tiny reader / writer for KiCad S-expression files (netlists, library tables, schematics, symbols).

parse() returns nested Python lists: (net (code "1") (name "GND")) -> ["net", ["code", "1"], ["name", "GND"]].
Quoted strings and bare atoms both come back as str. With keep_quotes=True a quoted string comes back
as a QStr (a str subclass), so dump() can write the tree out again with the same quoting - that is
what editing a schematic needs. The layout of the written text does not matter: KiCad re-saves the
file in its own canonical format (see schedit).
"""
import re

_TOKEN = re.compile(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+')
_ESCAPE = re.compile(r'\\(.)')
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}
_QUOTED = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_NEEDS_QUOTE = re.compile(r'[\s()"]')


class QStr(str):
    """A string that was (or must be) written in double quotes."""
    __slots__ = ()


def _unquote(tok):
    return _ESCAPE.sub(lambda m: _ESCAPES.get(m.group(1), m.group(1)), tok[1:-1])


def quote(text):
    return '"' + "".join(_QUOTED.get(c, c) for c in text) + '"'


def parse(text, keep_quotes=False):
    """First top-level expression of `text` as nested lists (None if there is none)."""
    stack = []
    cur = None
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        if tok == "(":
            new = []
            if cur is not None:
                cur.append(new)
                stack.append(cur)
            cur = new
        elif tok == ")":
            if not stack:
                return cur
            cur = stack.pop()
        elif cur is not None:
            if tok[0] == '"':
                cur.append(QStr(_unquote(tok)) if keep_quotes else _unquote(tok))
            else:
                cur.append(tok)
    return cur


def dump(node):
    """Text of a tree made by parse(keep_quotes=True) (or built by hand with QStr for strings)."""
    out = []

    def walk(n, depth):
        out.append("\n" + "\t" * depth + "(")
        first = True
        for c in n:
            if isinstance(c, list):
                walk(c, depth + 1)
                first = False
                continue
            if not first:
                out.append(" ")
            first = False
            if isinstance(c, QStr) or c == "" or _NEEDS_QUOTE.search(c):
                out.append(quote(c))
            else:
                out.append(str(c))
        out.append(")")

    walk(node, 0)
    return "".join(out).lstrip("\n") + "\n"


def extract(text, head):
    """Source text of the first '(head ...' expression, balanced - lets us parse one section of a
    huge file (the stackup of a .kicad_pcb, one symbol of a library) without tokenising all of it.
    None if absent."""
    start = text.find("(" + head)
    if start < 0:
        return None
    return balanced(text, start)


def balanced(text, start):
    """The balanced expression that begins at text[start] == '('."""
    depth = 0
    in_str = False
    i = start
    n = len(text)
    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
        i += 1
    return None


def children(node, name):
    """All sub-lists of `node` whose head is `name`."""
    return [c for c in node if isinstance(c, list) and c and c[0] == name]


def child(node, name):
    for c in node:
        if isinstance(c, list) and c and c[0] == name:
            return c
    return None


def value(node, name, default=""):
    """First scalar of the child called `name`: (name "GND") -> "GND"."""
    c = child(node, name)
    if c is None:
        return default
    for v in c[1:]:
        if isinstance(v, str):
            return v
    return default
