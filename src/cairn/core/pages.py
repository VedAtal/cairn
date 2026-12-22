from __future__ import annotations

import mimetypes
import re
import shutil
import subprocess
from html.parser import HTMLParser
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from ..db.schema import entries, entry_revisions
from ..models import EntryFields, NodeFields
from . import write
from .access import Scope
from .write import BODY_LIMITS, WriteError

_HEADING = re.compile(r"^## +(.+?)\s*$", re.M)
_TEXT_SUFFIXES = {".md", ".txt", ".csv", ".tsv", ".json", ".log", ".yaml", ".yml", ".xml", ".sql", ".py", ".ts", ".sh"}


def split_sections(content: str) -> list[tuple[str, str]]:
    parts = _HEADING.split(content)
    sections = [("Overview", parts[0].strip())] if parts[0].strip() else []
    return sections + [(parts[i].strip(), parts[i + 1].strip()) for i in range(1, len(parts), 2)]


async def create(conn: AsyncConnection, scope: Scope, project_id: int | None, parent_id: int | None,
                 fields: NodeFields, content: str) -> int:
    node_id = await write.create_node(conn, scope, project_id, parent_id, fields, None)
    for heading, body in split_sections(content):
        await write.add_entry(conn, scope, node_id, EntryFields(type="section", title=heading, body=body), [])
    return node_id


async def add_section(conn: AsyncConnection, scope: Scope, node_id: int, heading: str, body: str,
                      after: int | None) -> int:
    extra = None  # without after, add_entry puts it last
    if after is not None:
        order = await write.section_positions(conn, node_id)
        ids = [i for i, _ in order]
        if after not in ids:
            raise WriteError("after must be a section of this page")
        at = ids.index(after)
        extra = {"position": (order[at][1] + order[at + 1][1]) / 2 if at + 1 < len(order) else order[at][1] + 1}
    return await write.add_entry(conn, scope, node_id, EntryFields(type="section", title=heading, body=body), [],
                                 extra=extra)


async def edit(conn: AsyncConnection, scope: Scope, entry_id: int, old: str, new: str,
               base_revision: int | None) -> int:
    entry, _ = await write.get_entry(conn, scope, entry_id)
    found = entry.body.count(old) if old else 0
    if found != 1:
        raise WriteError(f"old text found {found} times; it must match the body exactly once: get it again and "
                         "quote more around the change", "no_match")
    return await write.update_entry(conn, scope, entry_id, base_revision, EntryFields(body=entry.body.replace(
        old, new, 1)), [])


async def set_status(conn: AsyncConnection, scope: Scope, node_id: int | None, item_id: int | None, text: str | None,
                     state: str | None) -> tuple[int, int]:
    if item_id is not None:
        entry, _ = await write.get_entry(conn, scope, item_id)
        if entry.type != "status":
            raise WriteError("ref must be a status item")
        # One line of current state: the latest word wins, so no base_revision.
        rev = await write.update_entry(conn, scope, item_id, entry.rev, EntryFields(title=text, state=state), [])
        if rev == entry.rev:  # the same words again: still true
            await write.verify_entry(conn, scope, item_id)
        return item_id, rev
    if node_id is None or not text:
        raise WriteError("a new status item needs page and text")
    new_id = await write.add_entry(conn, scope, node_id, EntryFields(type="status", title=text, state=state), [])
    return new_id, 1


async def attach(conn: AsyncConnection, scope: Scope, node_id: int, *, name: str, url: str | None,
                 mime: str | None, body: str, stored: tuple[str, int] | None) -> tuple[int, int]:
    if stored:
        sha, size = stored
        mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
        meta: dict[str, Any] = {"name": name, "mime": mime, "size": size, "sha256": sha}
    else:
        meta = {"name": name, "url": url, "mime": mime}
    limit = BODY_LIMITS["artifact"][0]
    if len(body) > limit:
        body, meta["truncated"] = body[:limit], True
    fields = EntryFields(type="artifact", title=name[:write.MAX_TITLE], body=body)
    same = (await conn.execute(select(entries.c.id, entries.c.rev).where(
        entries.c.node_id == node_id, entries.c.type == "artifact", entries.c.title == fields.title,
        entries.c.is_searchable))).first()
    if same:  # the same name on the same page is a new version of it
        return same.id, await write.update_entry(conn, scope, same.id, same.rev, fields, [], extra=meta)
    return await write.add_entry(conn, scope, node_id, fields, [], extra=meta), 1


async def file_shas(conn: AsyncConnection, entry_id: int) -> set[str]:
    revisions = select(entry_revisions.c.meta).where(entry_revisions.c.entry_id == entry_id)
    metas = [*(await conn.execute(select(entries.c.meta).where(entries.c.id == entry_id))).scalars(),
             *(await conn.execute(revisions)).scalars()]
    return {m["sha256"] for m in metas if m and m.get("sha256")}


async def unreferenced(conn: AsyncConnection, shas: set[str]) -> set[str]:
    kept = set()
    for table in (entries, entry_revisions):
        for m in (await conn.execute(select(table.c.meta).where(table.c.type == "artifact"))).scalars():
            if m and m.get("sha256") in shas:
                kept.add(m["sha256"])
    return shas - kept


def extract(data: bytes, suffix: str, mime: str) -> str:
    if mime.startswith("text/html") or suffix in (".html", ".htm"):
        parser = _Text()
        parser.feed(data.decode(errors="replace"))
        return re.sub(r"\n\s*\n+", "\n\n", "".join(parser.parts)).strip()
    if mime.startswith("text/") or suffix in _TEXT_SUFFIXES or mime == "application/json":
        return data.decode(errors="replace")
    if mime == "application/pdf":
        tool = shutil.which("pdftotext")
        if tool is None:
            raise WriteError("no PDF text extractor here (poppler's pdftotext): read the PDF and pass its text",
                             "needs_text")
        done = subprocess.run([tool, "-layout", "-", "-"], input=data, capture_output=True, timeout=60, check=False)
        return done.stdout.decode(errors="replace")
    return ""


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._skip += tag in ("script", "style")
        if tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        self._skip -= tag in ("script", "style") and self._skip > 0

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)
