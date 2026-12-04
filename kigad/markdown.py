# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Markdown -> the small HTML subset wx.html.HtmlWindow renders (no CSS): headings, bold, italic,
inline code, fenced code, bullet / numbered lists, tables, links, rules. Anything else passes
through as escaped text, so a half-streamed answer never breaks the page."""
import os
import re
import struct
from html import escape

CODE_BG = "#262a30"
CODE_FG = "#e6d9a8"
LINK = "#8ab4f8"
DIM = "#aab2bd"

_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_ITALIC = re.compile(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])|(?<![\w_])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w_])")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_BARE_URL = re.compile(r"(?<![\"'>=])\b(https?://[^\s<]+[^\s<.,;:!?)\]])")
_BULLET = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_NUMBER = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*$")
_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_IMAGE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)\s*$")


def _png_size(path):
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
    except Exception:
        pass
    return None


def _image(alt, path, image_dir, max_width):
    """A picture the plugin itself saved (never an arbitrary file the text happens to name)."""
    full = os.path.normpath(path)
    ok = bool(image_dir) and os.path.dirname(full).lower() == os.path.normpath(image_dir).lower() and os.path.isfile(full)
    size = _png_size(full) if ok else None
    if not size or not size[0]:
        return '<p><font color="%s"><i>[picture: %s]</i></font></p>' % (DIM, escape(alt or "image"))
    w = min(size[0], max(int(max_width), 120))
    h = max(int(size[1] * w / float(size[0])), 1)
    src = full.replace("\\", "/")
    return ('<p><a href="file:///%s"><img src="%s" width="%d" height="%d"></a><br>'
            '<font color="%s" size="-1">%s - click to open</font></p>' % (src, src, w, h, DIM, escape(alt or "image")))


def inline(text):
    """Inline markup of one line (the text is escaped here)."""
    parts = []
    pos = 0
    for m in _INLINE_CODE.finditer(text):          # code spans are literal: format around them
        parts.append(_emphasis(text[pos:m.start()]))
        parts.append('<font color="%s"><tt>%s</tt></font>' % (CODE_FG, escape(m.group(1))))
        pos = m.end()
    parts.append(_emphasis(text[pos:]))
    return "".join(parts)


def _emphasis(text):
    s = escape(text, quote=False)
    s = _LINK.sub(lambda m: '<a href="%s"><font color="%s">%s</font></a>' % (m.group(2), LINK, m.group(1)), s)
    s = _BARE_URL.sub(lambda m: '<a href="%s"><font color="%s">%s</font></a>' % (m.group(1), LINK, m.group(1)), s)
    s = _BOLD.sub(lambda m: "<b>%s</b>" % (m.group(1) or m.group(2)), s)
    s = _ITALIC.sub(lambda m: "<i>%s</i>" % (m.group(1) or m.group(2)), s)
    return s


def _cells(line):
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip() for c in line.split("|")]


def to_html(md, image_dir=None, image_width=420):
    lines = (md or "").replace("\r\n", "\n").split("\n")
    out = []
    para = []
    lists = []                 # stack of open list tags
    i = 0

    def flush_para():
        if para:
            out.append("<p>" + "<br>".join(para) + "</p>")
            del para[:]

    def close_lists(depth=0):
        while len(lists) > depth:
            out.append("</%s>" % lists.pop())

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if stripped.startswith("```"):                      # fenced code (also when the fence is still open)
            flush_para()
            close_lists()
            code = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            i += 1
            out.append('<table width="100%%" cellpadding="5" cellspacing="0" bgcolor="%s"><tr><td>'
                       '<font color="%s"><pre>%s</pre></font></td></tr></table>'
                       % (CODE_BG, CODE_FG, escape("\n".join(code), quote=False)))
            continue

        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]) and "-" in lines[i + 1]:
            flush_para()
            close_lists()
            rows = [_cells(line)]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(_cells(lines[i]))
                i += 1
            html = ['<table border="1" cellpadding="3" cellspacing="0">']
            for r, row in enumerate(rows):
                tag = "th" if r == 0 else "td"
                html.append("<tr>" + "".join("<%s>%s</%s>" % (tag, inline(c), tag) for c in row) + "</tr>")
            html.append("</table>")
            out.append("".join(html))
            continue

        if not stripped:
            flush_para()
            close_lists()
            i += 1
            continue

        m = _IMAGE.match(stripped)
        if m:
            flush_para()
            close_lists()
            out.append(_image(m.group(1), m.group(2), image_dir, image_width))
            i += 1
            continue

        m = _HEADING.match(stripped)
        if m:
            flush_para()
            close_lists()
            level = len(m.group(1))
            size = "+2" if level == 1 else "+1" if level == 2 else "+0"
            out.append('<p><font size="%s"><b>%s</b></font></p>' % (size, inline(m.group(2))))
            i += 1
            continue

        if _RULE.match(line):
            flush_para()
            close_lists()
            out.append("<hr>")
            i += 1
            continue

        m = _BULLET.match(line) or _NUMBER.match(line)
        if m:
            flush_para()
            depth = len(m.group(1).replace("\t", "    ")) // 2 + 1
            tag = "ul" if _BULLET.match(line) else "ol"
            close_lists(depth)
            while len(lists) < depth:
                lists.append(tag)
                out.append("<%s>" % tag)
            out.append("<li>%s</li>" % inline(m.group(3)))
            i += 1
            continue

        if lists and line.startswith(("  ", "\t")):          # continuation of a list item
            out.append("<br>" + inline(stripped))
            i += 1
            continue

        close_lists()
        para.append(inline(stripped))
        i += 1

    flush_para()
    close_lists()
    return "".join(out)
