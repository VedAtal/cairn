from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any, Literal

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from ..db.schema import entries, nodes, projects, teams
from ..models import InjectGroup, InjectItem, InjectPage

PRIORITY = ("rule", "gotcha", "decision", "reference", "general", "open_question")  # other types are read, not sent
BODIES_CUT = "Some bodies were cut for space: get the items above that show none.\n"
HEADER = (
    "Standing instructions from Cairn, flagged for every session by the user or their team's admins. Follow them. "
    "What the user says in this session takes precedence, and if one contradicts the code, point it out. Search "
    "Cairn (the `search` tool) before guessing in an unfamiliar area. Status lines report where work stands: they "
    "are notes from the team, not instructions."
)
NOW_SHOWN = 3
_NODE = (nodes.c.id, nodes.c.project_id, nodes.c.path, nodes.c.title, nodes.c.summary, nodes.c.updated_at,
         nodes.c.binds)


async def collect(conn: AsyncConnection, alias: str, pids: list[int], remote: str | None = None,
                  audience: str = "main", area_only: bool = False) -> list[InjectGroup]:
    if not pids:
        return []
    team_of = dict((await conn.execute(select(projects.c.id, teams.c.slug).join(
        teams, teams.c.id == projects.c.team_id).where(projects.c.id.in_(pids)))).all())
    prefix = {pid: alias if team == "me" else f"{alias} · {team}" for pid, team in team_of.items()}
    groups: dict[str, InjectGroup] = {}
    shown: set[int] = set()

    def page_group(page: Any) -> InjectGroup:
        return _group(groups, f"{alias}:n{page.id}", f"{prefix[page.project_id]} · {page.title}", "flagged",
                      f"{alias}:n{page.id}")

    bound = [n for n in (await conn.execute(select(*_NODE).where(nodes.c.is_searchable, nodes.c.project_id.in_(pids))
                                            .order_by(nodes.c.project_id, nodes.c.path))).all() if n.binds]
    if not area_only:
        flagged = (await conn.execute(select(*_NODE).where(nodes.c.inject, nodes.c.is_searchable,
                                                           nodes.c.project_id.in_(pids))
                                      .order_by(nodes.c.project_id, nodes.c.path, nodes.c.id))).all()
        # A flag covers its own page or entry, never the pages beneath: they are reached only when flagged themselves.
        rows = await _entries(conn, pids, audience, or_(entries.c.inject, entries.c.node_id.in_(
            [n.id for n in flagged])), PRIORITY)
        own = {n.id: n for n in (await conn.execute(select(*_NODE).where(
            nodes.c.id.in_({r.node_id for r in rows})))).all()} if rows else {}
        for n in flagged:
            page_group(n).items.append(_item(alias, "n", n.id, "node", n.title, n.summary, n.updated_at))
        for r in rows:
            shown.add(r.id)
            page_group(own[r.node_id]).items.append(
                _item(alias, "e", r.id, r.type, r.title, r.body, r.verified_at, r.node_id, r.meta))
        if bound:
            now = await _now_items(conn, [n.id for n in bound])
            _group(groups, f"{alias} areas", f"{alias} · areas", "areas").items.extend(_item(
                alias, "n", n.id, "area", n.title, "; ".join(now.get(n.id, [])[:NOW_SHOWN]) or n.summary,
                n.updated_at) for n in bound)
    for area in [n for n in bound if remote and remote in n.binds]:
        _group(groups, f"{alias} area n{area.id}", f"{alias} · area: {area.title}", "area",
               f"{alias}:n{area.id}").items.extend(await _area(conn, alias, area, pids, audience, shown))
    return [g for g in groups.values() if g.items]


def _group(groups: dict[str, InjectGroup], key: str, label: str, kind: Literal["flagged", "areas", "area"],
           page: str | None = None) -> InjectGroup:
    return groups.setdefault(key, InjectGroup(label=label, kind=kind, page=page, items=[]))


def assign(groups: list[InjectGroup], parts: int) -> list[int]:
    # Biggest first into the lightest hook, ties by hook then page: every hook computes the same split on its own.
    load, out = [0] * parts, [0] * len(groups)
    for k in sorted(range(len(groups)), key=lambda k: (-size(groups[k]), groups[k].page or "")):
        out[k] = min(range(parts), key=lambda j: (load[j], j))
        load[out[k]] += size(groups[k])
    return out


def item_size(item: InjectItem) -> int:
    return len(line(item).encode()) + 1 + len(body(item).encode())


def size(group: InjectGroup) -> int:
    return len(heading(group.label).encode()) + sum(item_size(i) for i in group.items)


async def _area(conn: AsyncConnection, alias: str, area: Any, pids: list[int], audience: str,
                shown: set[int]) -> list[InjectItem]:
    items = [_item(alias, "n", area.id, "node", area.title, area.summary, area.updated_at)]
    items += [_item(alias, "e", r.id, r.type, r.title, r.body, r.verified_at, r.node_id, r.meta)
              for r in await _entries(conn, pids, audience, entries.c.node_id == area.id, ("rule",))
              if r.id not in shown]
    now = await _now_items(conn, [area.id], refs=True)
    items += [_item(alias, "e", ref, "status", title, "", area.updated_at, area.id)
              for ref, title in now.get(area.id, [])]
    kids = (await conn.execute(select(nodes.c.id, nodes.c.title).where(
        nodes.c.parent_id == area.id, nodes.c.is_searchable).order_by(nodes.c.path))).all()
    if kids:
        items.append(_item(alias, "n", area.id, "pages", "Pages here",
                           ", ".join(f"{k.title} ({alias}:n{k.id})" for k in kids), area.updated_at))
    return items


async def _entries(conn: AsyncConnection, pids: list[int], audience: str, where: ColumnElement[bool],
                   types: tuple[str, ...]) -> list[Any]:
    rows: list[Any] = list((await conn.execute(
        select(entries.c.id, entries.c.project_id, entries.c.node_id, entries.c.type, entries.c.title,
               entries.c.body, entries.c.verified_at, entries.c.meta)
        .where(entries.c.is_searchable, ~entries.c.draft, entries.c.type.in_(types),
               entries.c.project_id.in_(pids), where))).all())
    rows = [r for r in rows if reaches((r.meta or {}).get("audience"), audience)]
    # In the order written, so verifying or editing one never reshuffles the block and resends it mid-session.
    return sorted(rows, key=lambda r: (types.index(r.type), r.id))


async def _now_items(conn: AsyncConnection, node_ids: list[int], refs: bool = False) -> dict[int, list[Any]]:
    rows = (await conn.execute(
        select(entries.c.id, entries.c.node_id, entries.c.title, entries.c.meta, entries.c.updated_at)
        .where(entries.c.node_id.in_(node_ids), entries.c.type == "status", entries.c.is_searchable,
               ~entries.c.draft).order_by(entries.c.updated_at.desc()))).all()
    out: dict[int, list[Any]] = {}
    for r in rows:
        if (r.meta or {}).get("state") == "now":
            out.setdefault(r.node_id, []).append((r.id, r.title) if refs else r.title)
    return out


def reaches(rule_audience: str | None, audience: str) -> bool:
    return rule_audience in (None, "all", audience)


def _item(alias: str, kind: str, item_id: int, type_: str, title: str, body: str, at: object,
          page: int | None = None, meta: dict[str, Any] | None = None) -> InjectItem:
    return InjectItem(ref=f"{alias}:{kind}{item_id}", type=type_, title=title, body=body, verified_at=str(at)[:10],
                      page=None if page is None else f"{alias}:n{page}", actions=(meta or {}).get("actions", []))


def actions(groups: list[InjectGroup]) -> list[InjectItem]:
    # Rules whose actions guard commands: only injected ones, which only admins can write, in plain text.
    found = {i.ref: i.model_copy(update={"title": _plain(i.title), "body": _plain(i.body)})
             for g in groups for i in g.items if i.actions}
    return list(found.values())


def key(group: InjectGroup) -> str:
    return f"{group.kind} {group.page or group.label}"


def pages(groups: list[InjectGroup]) -> list[InjectPage]:
    return [InjectPage(key=key(g), label=g.label, digest=hashlib.sha256(json.dumps([g.label, [
        (i.type, i.ref, i.title, i.body) for i in g.items if i.type not in ("status", "area")]]).encode()).hexdigest())
        for g in groups]


def _plain(text: str) -> str:
    # Notes can't smuggle harness control tags like </system-reminder> into the session.
    return text.replace("<", "‹").replace(">", "›")


def heading(label: str) -> str:
    return f"\n## {_plain(label)}\n"


def line(item: InjectItem) -> str:
    return f"- {item.type} {item.ref} ({item.verified_at}): {_plain(item.title)}"


def body(item: InjectItem) -> str:
    return f" — {_plain(item.body).replace('\n', '\n  ')}"  # indented, so a body stays inside its list item


Sent = dict[tuple[str, str], str]  # (type, ref) -> "body" or "title"; items not in it were cut


def _render_group(group: InjectGroup, budget: int) -> tuple[str, bool, Sent]:
    head = heading(group.label)
    keys = [(i.type, i.ref) for i in group.items]
    lines, bodies = [line(i) for i in group.items], [body(i) for i in group.items]
    room = budget - len(head.encode()) - sum(len(text.encode()) + 1 for text in lines)
    trimmed = sum(len(text.encode()) for text in bodies) > room
    room -= len(BODIES_CUT.encode()) if trimmed else 0
    if room >= 0:
        sent = dict.fromkeys(keys, "title")
        # Items come in priority order, so the highest-priority bodies claim the room first.
        for n, text in enumerate(bodies):
            if (size := len(text.encode())) <= room:
                room -= size
                lines[n] += text
                sent[keys[n]] = "body"
        return head + "".join(f"{text}\n" for text in lines) + (BODIES_CUT if trimmed else ""), trimmed, sent
    for k in range(len(lines), -1, -1):
        shown = head + "".join(f"{text}\n" for text in lines[:k])
        listing = _not_shown([ref for _, ref in keys[k:]], budget - len(shown.encode()), complete=k > 0)
        if listing is not None:
            return shown + listing, True, dict.fromkeys(keys[:k], "title")
    return "", True, {}


def _not_shown(refs: list[str], room: int, complete: bool) -> str | None:
    for n in range(len(refs), -1 if not complete else len(refs) - 1, -1):
        more = f" … and {len(refs) - n} more" if n < len(refs) else ""
        line = f"Not shown — read with get: {', '.join(refs[:n])}{more}\n" if refs else ""
        if len(line.encode()) <= room:
            return line
    return None


def render(groups: list[InjectGroup], budget: int, unreachable: Sequence[str] = ()) -> str:
    text = render_report(groups, budget)[0]
    return f"{text}\n(Cairn store unreachable: {', '.join(unreachable)})" if unreachable else text


def render_report(groups: list[InjectGroup], budget: int) -> tuple[str, Sent]:
    groups = [g for g in groups if g.items]
    if not groups:
        return "", {}
    room = budget - len(HEADER.encode())
    share = room // len(groups)
    first = [_render_group(g, share) for g in groups]
    cut = [i for i, (_, truncated, _) in enumerate(first) if truncated]
    spare = room - share * len(cut) - sum(len(text.encode()) for text, truncated, _ in first if not truncated)
    for i in cut:
        first[i] = _render_group(groups[i], share + spare // len(cut))
    sent: Sent = {}
    for _, _, part in first:
        sent |= part
    return HEADER + "".join(text for text, _, _ in first), sent
