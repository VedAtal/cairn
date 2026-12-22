from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from ..db.schema import change_log, entries, entry_revisions, users
from ..models import Change, ChangesetOut, Draft, EntryFields
from . import write
from .access import Scope
from .write import WriteError, now

STAMP_WINDOW = timedelta(minutes=10)


async def stamp(conn: AsyncConnection, scope: Scope, refs: list[str], session: str, agent: str | None) -> int:
    # Hooks name the session after the call, since MCP calls carry none; a subagent's adds become drafts.
    rows = (await conn.execute(select(change_log.c.seq, change_log.c.ref, change_log.c.op).where(
        change_log.c.by == scope.principal.user_id, change_log.c.session.is_(None),
        change_log.c.at > now() - STAMP_WINDOW, change_log.c.ref.in_(refs)))).all()
    if not rows:
        return 0
    await conn.execute(update(change_log).where(change_log.c.seq.in_([r.seq for r in rows]))
                       .values(session=session, agent=agent))
    added = [int(r.ref[1:]) for r in rows if r.op == "add" and r.ref.startswith("e")]
    if agent and added:
        await conn.execute(update(entries).where(entries.c.id.in_(added)).values(draft=True))
    return len(rows)


async def drafts(conn: AsyncConnection, scope: Scope, alias: str, session: str | None,
                 agent: str | None) -> list[Draft]:
    q = select(entries.c.id, entries.c.type, entries.c.title, entries.c.node_id).where(
        entries.c.draft, entries.c.is_searchable, entries.c.project_id.in_(sorted(scope.readable)))
    if session:
        added = select(change_log.c.ref).where(change_log.c.session == session, change_log.c.op == "add")
        if agent:
            added = added.where(change_log.c.agent == agent)
        q = q.where(entries.c.id.in_([int(r[1:]) for r in (await conn.execute(added)).scalars() if r[0] == "e"]))
    return [Draft(ref=f"{alias}:e{r.id}", type=r.type, title=r.title, page=f"{alias}:n{r.node_id}")
            for r in await conn.execute(q.order_by(entries.c.id))]


async def changesets(conn: AsyncConnection, scope: Scope, alias: str, limit: int = 30) -> list[ChangesetOut]:
    rows = (await conn.execute(
        select(change_log, users.c.email).join(users, users.c.id == change_log.c.by)
        .where(change_log.c.project_id.in_(sorted(scope.readable))).order_by(change_log.c.seq.desc())
        .limit(2000))).all()
    groups: dict[tuple[Any, ...], list[Any]] = {}
    for r in rows:  # without a session (no hooks), one person's changes in one hour make a set
        key = ("s", r.by, r.session) if r.session else ("u", r.by, str(r.at)[:13])
        if key in groups or len(groups) < limit:
            groups.setdefault(key, []).append(r)
    unreviewed = await _unreviewed(conn, {int(r.ref[1:]) for rs in groups.values() for r in rs
                                          if r.ref.startswith("e")})
    out = []
    for key, rs in groups.items():
        changes = [Change(seq=r.seq, ref=f"{alias}:{r.ref}", op=r.op, by=r.email.split("@")[0], at=str(r.at)[:19],
                          summary=r.summary, session=r.session, agent=r.agent) for r in rs]
        ids = {int(r.ref[1:]) for r in rs if r.ref.startswith("e")}
        out.append(ChangesetOut(session=key[2] if key[0] == "s" else None,
                                agents=sorted({r.agent for r in rs if r.agent}), by=changes[0].by,
                                first=changes[-1].at, last=changes[0].at, changes=changes,
                                unreviewed=len(ids & unreviewed)))
    return out


async def _unreviewed(conn: AsyncConnection, ids: set[int]) -> set[int]:
    if not ids:
        return set()
    return set((await conn.execute(select(entries.c.id).where(
        entries.c.id.in_(ids), entries.c.reviewed_at.is_(None),
        entries.c.is_searchable))).scalars())


async def review(conn: AsyncConnection, scope: Scope, session: str) -> int:
    ids = await _session_entries(conn, scope, session)
    if not ids:
        return 0
    result = await conn.execute(update(entries).where(entries.c.id.in_(ids), entries.c.reviewed_at.is_(None))
                                .values(reviewed_at=now(), reviewed_by=scope.principal.user_id))
    return int(result.rowcount)


async def _session_entries(conn: AsyncConnection, scope: Scope, session: str) -> list[int]:
    refs = (await conn.execute(select(change_log.c.ref).distinct().where(*_own(scope, session)))).scalars()
    return [int(r[1:]) for r in refs if r.startswith("e")]


def _own(scope: Scope, session: str) -> tuple[Any, ...]:
    # A session id is only a label any writer can stamp: review and revert act on the caller's own changes.
    return (change_log.c.session == session, change_log.c.by == scope.principal.user_id,
            change_log.c.project_id.in_(sorted(scope.writable)))


async def revert(conn: AsyncConnection, scope: Scope, alias: str, session: str) -> dict[str, list[str]]:
    # Undo a session's changes that nothing later touched; the rest come back as conflicts.
    rows = (await conn.execute(select(change_log).where(*_own(scope, session)).order_by(change_log.c.seq))).all()
    if not rows:
        raise WriteError(f"no changes you can write in session {session}", "not_found")
    start = (await conn.execute(select(func.max(change_log.c.seq)))).scalar_one()
    by_ref: dict[str, list[Any]] = {}
    for r in rows:
        by_ref.setdefault(r.ref, []).append(r)
    done, conflicts = [], []
    for ref, ops in by_ref.items():
        later = (await conn.execute(select(change_log.c.seq).where(
            change_log.c.ref == ref, change_log.c.seq > ops[-1].seq,
            change_log.c.session.is_distinct_from(session)).limit(1))).first()
        kinds = [o.op for o in ops]
        if later or any(k in ("move", "update_node", "purge") for k in kinds):
            conflicts.append(f"{alias}:{ref}")
            continue
        kind, item_id = ref[0], int(ref[1:])
        if "add" in kinds or "create_node" in kinds:
            await write.archive(conn, scope, kind, item_id, f"reverted session {session}")
        else:  # an archived entry can't be restored, so unarchive first and re-archive last
            if kinds[-1] == "archive":
                await write.archive(conn, scope, kind, item_id, None, restore=True)
            if kind == "e" and "update" in kinds:
                await _restore(conn, scope, item_id, kinds.count("update"))
            if kinds[-1] == "unarchive":
                await write.archive(conn, scope, kind, item_id, None)
        done.append(f"{alias}:{ref}")
    await conn.execute(update(change_log).where(change_log.c.seq > start, change_log.c.by == scope.principal.user_id)
                       .values(session=f"revert:{session}"[:64]))
    return {"reverted": done, "conflicts": conflicts}


async def _restore(conn: AsyncConnection, scope: Scope, entry_id: int, updates: int) -> None:
    entry, _ = await write.get_entry(conn, scope, entry_id)
    old = (await conn.execute(select(entry_revisions).where(
        entry_revisions.c.entry_id == entry_id, entry_revisions.c.rev == entry.rev - updates))).first()
    if old is None:
        return
    fields = EntryFields(type=old.type, title=old.title, body=old.body, keywords=old.keywords)
    await write.update_entry(conn, scope, entry_id, entry.rev, fields, [], extra=old.meta or {})


async def expire_status(conn: AsyncConnection, ttl: timedelta) -> int:
    rows = (await conn.execute(select(entries).where(entries.c.type == "status", entries.c.is_searchable,
                                                     entries.c.verified_at < now() - ttl))).all()
    for e in rows:  # the log names the last updater: the change has no other author
        await write.set_archived(conn, e, {"archived_at": now(), "archive_reason": f"not confirmed in {ttl.days} days"},
                                 False, "expire", e.updated_by)
    return len(rows)
