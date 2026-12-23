from __future__ import annotations

import re

from markupsafe import Markup, escape

REF = re.compile(r"\b([a-z][a-z0-9-]{0,31}:[enp]\d+)\b")
_HEADING = re.compile(r"(#{1,4}) +(.*)")
_ITEM = re.compile(r"\s*([-*]|\d+[.)]) +(.*)")
# Code is matched first, so stars inside it stay; stars against a word or a space, as in 2 ** 3, aren't bold.
_BOLD = re.compile(r"<code>.*?</code>|(?<![\w*])\*\*(?=\S)((?:<code>.*?</code>|(?!\*\*|<code>).)+)(?<=\S)\*\*(?![\w*])")


def inline(text: str) -> str:
    parts = text.split("`")
    out = []
    for i, part in enumerate(parts):
        if i % 2 and i < len(parts) - 1:
            out.append(f"<code>{escape(part)}</code>")
        else:
            plain = str(escape(part if i % 2 == 0 else "`" + part))
            out.append(REF.sub(r'<a class="cite" href="/ui/r/\1">\1</a>', plain))
    return _BOLD.sub(lambda m: f"<strong>{m[1]}</strong>" if m[1] else m[0], "".join(out))


def markdown(text: str) -> Markup:
    html: list[str] = []
    para: list[str] = []
    items: list[str] = []
    kind = "ul"

    def flush() -> None:
        if para:
            html.append(f"<p>{inline(' '.join(para))}</p>")
        if items:
            html.append(f"<{kind}>{''.join(f'<li>{inline(i)}</li>' for i in items)}</{kind}>")
        para.clear()
        items.clear()

    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            flush()
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("```")), len(lines))
            html.append(f"<pre><code>{escape(chr(10).join(lines[i + 1:end]))}</code></pre>")
            i = end + 1
            continue
        if m := _HEADING.match(line):
            flush()
            level = 3 if len(m[1]) < 4 else 4  # the section's own title is the h2
            html.append(f"<h{level}>{inline(m[2])}</h{level}>")
        elif m := _ITEM.match(line):
            new = "ul" if m[1] in ("-", "*") else "ol"
            if para or (items and new != kind):
                flush()
            kind = new
            items.append(m[2])
        elif not line.strip():
            flush()
        elif items and line.startswith(" "):
            items[-1] += " " + line.strip()
        else:
            if items:
                flush()
            para.append(line.strip())
        i += 1
    flush()
    return Markup("".join(html))


def highlight(text: str, rx: re.Pattern[str] | None) -> Markup:
    out, at = [], 0
    for m in rx.finditer(text) if rx else ():
        if m.end() > m.start():
            out += [str(escape(text[at:m.start()])), f"<mark>{escape(m.group())}</mark>"]
            at = m.end()
    return Markup("".join([*out, str(escape(text[at:]))]))
