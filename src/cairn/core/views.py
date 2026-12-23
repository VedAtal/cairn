from __future__ import annotations

import asyncio
from collections.abc import Sequence
from functools import cache
from itertools import combinations
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from ..db.schema import change_log, entries, links, nodes, projects, users
from ..models import Archived, Change, Graph, GraphEdge, GraphNode, LinkOut
from .access import Scope
from .analyzer import analyze


async def _visible(conn: AsyncConnection, scope: Scope, pairs: set[tuple[str, int]]) -> dict[tuple[str, int], Any]:
    """Titles (and node ids) of the given items that the reader can see and that aren't archived."""
    out: dict[tuple[str, int], Any] = {}
    for kind, table in (("e", entries), ("n", nodes)):
        ids = [i for k, i in pairs if k == kind]
        if not ids:
            continue
        node_col = table.c.node_id if kind == "e" else table.c.id
        rows = await conn.execute(select(table.c.id, table.c.title, node_col.label("node")).where(
            table.c.id.in_(ids), table.c.is_searchable, table.c.project_id.in_(scope.readable)))
        out |= {(kind, r.id): r for r in rows}
    return out


async def links_of(conn: AsyncConnection, scope: Scope, alias: str, kind: str, item_id: int
                   ) -> tuple[list[LinkOut], list[LinkOut]]:
    outgoing = (await conn.execute(select(links.c.to_kind, links.c.to_id, links.c.reason).where(
        links.c.from_kind == kind, links.c.from_id == item_id).order_by(links.c.id))).all()
    incoming = (await conn.execute(select(links.c.from_kind, links.c.from_id, links.c.reason).where(
        links.c.to_kind == kind, links.c.to_id == item_id).order_by(links.c.id))).all()
    seen = await _visible(conn, scope, {(r[0], r[1]) for r in [*outgoing, *incoming]})
    return ([LinkOut(ref=f"{alias}:{k}{i}", title=seen[(k, i)].title, reason=why)
             for k, i, why in outgoing if (k, i) in seen],
            [LinkOut(ref=f"{alias}:{k}{i}", title=seen[(k, i)].title, reason=why)
             for k, i, why in incoming if (k, i) in seen])


async def changes(conn: AsyncConnection, scope: Scope, alias: str, before: int | None, limit: int) -> list[Change]:
    q = (select(change_log, users.c.email).join(users, users.c.id == change_log.c.by)
         .where(change_log.c.project_id.in_(scope.readable)).order_by(change_log.c.seq.desc()).limit(limit))
    if before:
        q = q.where(change_log.c.seq < before)
    return [Change(seq=r.seq, ref=f"{alias}:{r.ref}", op=r.op, by=r.email.split("@")[0], at=str(r.at)[:19],
                   summary=r.summary) for r in await conn.execute(q)]


async def archived(conn: AsyncConnection, scope: Scope, alias: str, limit: int = 200) -> list[Archived]:
    out = []
    for kind, table in (("e", entries), ("n", nodes)):
        rows = await conn.execute(
            select(table.c.id, table.c.title, table.c.archive_reason, table.c.archived_at, users.c.email)
            .join(users, users.c.id == table.c.archived_by)
            .where(table.c.archived_at.is_not(None), table.c.project_id.in_(scope.readable))
            .order_by(table.c.archived_at.desc()).limit(limit))
        out += [Archived(ref=f"{alias}:{kind}{r.id}", title=r.title, reason=r.archive_reason,
                         by=r.email.split("@")[0], at=str(r.archived_at)[:19]) for r in rows]
    return sorted(out, key=lambda a: a.at, reverse=True)[:limit]


GRAPH_ENTRIES = 4000  # the newest; links of the rest fold onto their pages
RARE = 8  # a word in more entries than this says little about any two of them


def associations(rows: Sequence[Any], alias: str) -> list[GraphEdge]:
    """Each entry's two closest others, by the rare words their titles and keywords share."""
    terms_of = cache(analyze)  # stemming is most of the cost, and words repeat
    words = {r.id: {t: w.strip(".,;:()'\"").lower() for w in f"{r.title} {' '.join(r.keywords)}".split()
                    for t in terms_of(w)} for r in rows}
    holders: dict[str, list[int]] = {}
    for i, terms in words.items():
        for t in terms:
            holders.setdefault(t, []).append(i)
    shared: dict[tuple[int, int], list[str]] = {}
    for t, ids in holders.items():
        if 2 <= len(ids) <= RARE:
            for pair in combinations(sorted(ids), 2):
                shared.setdefault(pair, []).append(t)
    closest: dict[int, list[tuple[float, tuple[int, int]]]] = {}
    for pair, common in shared.items():
        # One word in common is mostly chance, and a compound is one word of several terms.
        if all(len({words[i][t] for t in common}) > 1 for i in pair):
            for i in pair:
                closest.setdefault(i, []).append((sum(1 / len(holders[t]) for t in common), pair))
    kept = sorted({pair for near in closest.values() for _, pair in sorted(near, reverse=True)[:2]})
    reasons = {(a, b): sorted({words[a][t] for t in shared[a, b]}) for a, b in kept}
    return [GraphEdge(source=f"{alias}:e{a}", target=f"{alias}:e{b}", count=len(why), reasons=why, kind="terms")
            for (a, b), why in reasons.items()]


async def graph(conn: AsyncConnection, scope: Scope, alias: str, project_id: int | None) -> Graph:
    # None draws every readable project under a root each; a link of an entry that isn't drawn folds onto its page.
    if project_id is not None:
        scope.require_read(project_id)
    pids = [project_id] if project_id is not None else sorted(scope.readable)
    rows = (await conn.execute(select(nodes.c.id, nodes.c.parent_id, nodes.c.project_id, nodes.c.title, nodes.c.inject,
                                      nodes.c.created_at)
                               .where(nodes.c.project_id.in_(pids), nodes.c.is_searchable)
                               .order_by(nodes.c.project_id, nodes.c.path))).all()
    counts: dict[int, int] = dict((await conn.execute(select(entries.c.node_id, func.count()).where(
        entries.c.project_id.in_(pids), entries.c.is_searchable).group_by(entries.c.node_id))).all())
    live = {r.id for r in rows}
    notes = [r for r in await conn.execute(
        select(entries.c.id, entries.c.node_id, entries.c.type, entries.c.title, entries.c.keywords, entries.c.inject,
               entries.c.draft, entries.c.created_at).where(entries.c.project_id.in_(pids), entries.c.is_searchable)
        .order_by(entries.c.id.desc()).limit(GRAPH_ENTRIES)) if r.node_id in live]
    roots = [] if project_id is not None else [
        GraphNode(ref=f"{alias}:p{pr.id}", title=pr.name, parent=None, entries=0, inject=False, type="project")
        for pr in await conn.execute(select(projects.c.id, projects.c.name).where(projects.c.id.in_(pids)))]
    top = (lambda r: None) if project_id is not None else (lambda r: f"{alias}:p{r.project_id}")
    graph_nodes = roots + [GraphNode(ref=f"{alias}:n{r.id}", title=r.title, inject=r.inject,
                                     entries=counts.get(r.id, 0), at=str(r.created_at)[:19],
                                     parent=f"{alias}:n{r.parent_id}" if r.parent_id in live else top(r))
                           for r in rows] + [
        GraphNode(ref=f"{alias}:e{r.id}", title=r.title, inject=r.inject, entries=0, type=r.type, draft=r.draft,
                  at=str(r.created_at)[:19], parent=f"{alias}:n{r.node_id}") for r in notes]
    raw = (await conn.execute(select(links.c.from_kind, links.c.from_id, links.c.to_kind, links.c.to_id,
                                     links.c.reason).where(links.c.project_id.in_(pids)))).all()
    seen = await _visible(conn, scope, {(r[0], r[1]) for r in raw} | {(r[2], r[3]) for r in raw})
    drawn = {n.ref for n in graph_nodes}
    edges: dict[tuple[str, str], list[str]] = {}
    for fk, fi, tk, ti, why in raw:
        a, b = (ref if (ref := f"{alias}:{k}{i}") in drawn else f"{alias}:n{seen[k, i].node}" if (k, i) in seen else ""
                for k, i in ((fk, fi), (tk, ti)))
        if a in drawn and b in drawn and a != b:
            edges.setdefault((a, b), []).append(why)
    return Graph(nodes=graph_nodes, edges=[GraphEdge(source=s, target=t, count=len(w), reasons=w[:3])
                                           for (s, t), w in edges.items()]
                 + await asyncio.to_thread(associations, notes, alias))
