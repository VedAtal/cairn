from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import re
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from textwrap import shorten
from typing import Any, Protocol, TypeVar
from urllib.parse import unquote

import httpx
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .. import files
from ..db.schema import entries, entry_revisions, nodes, projects, teams, users, write_ops
from ..models import (
    PAGE_TYPES,
    AdminRequest,
    AdminResponse,
    Archived,
    Brief,
    Change,
    ChangesetOut,
    Draft,
    EntryFields,
    GetRequest,
    GetResponse,
    Graph,
    GrepHit,
    HitOut,
    InjectGroup,
    InjectRequest,
    Item,
    Listed,
    MapNode,
    MapProject,
    MapRequest,
    MapResponse,
    MapStore,
    NodeFields,
    NodeHitOut,
    PageRequest,
    Revision,
    Rule,
    SearchRequest,
    SearchResponse,
    SessionOp,
    StampRequest,
    WriteRequest,
    WriteResponse,
)
from . import admin, inject, pages, sessions, views, write
from .access import NotFound, Principal, Scope, scope_for
from .blobs import Blobs, FolderBlobs
from .refs import Ref, RefError, parse
from .search import NODE_LIMIT, Hit, Within, grep, listing, parse_concepts, provenance, search
from .write import Links

MAX_CHILDREN = 30
_PATH_REF = re.compile(r"^([a-z][a-z0-9-]{0,31}):([a-z0-9_]{1,48})/([a-z0-9_]{1,48})((?:/[a-z0-9_]{1,48})*)$")
REF_KEYS = {"refs", "root", "within", "ref", "node", "project", "to", "unlink", "page", "after"}
M = TypeVar("M", bound=BaseModel)


class StoreUnavailable(Exception):
    pass


class RemoteError(Exception):
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        super().__init__(body.get("message", "remote error"))
        self.status, self.body = status, body


def _line(summary: str) -> str:
    return shorten(summary, 120, placeholder="…")


class Store(Protocol):
    alias: str

    async def search(self, p: Principal, req: SearchRequest) -> SearchResponse: ...
    async def get(self, p: Principal, req: GetRequest) -> GetResponse: ...
    async def map(self, p: Principal, req: MapRequest) -> MapResponse: ...
    async def write(self, p: Principal, req: WriteRequest) -> WriteResponse: ...
    async def admin(self, p: Principal, req: AdminRequest) -> AdminResponse: ...
    async def inject(self, p: Principal, req: InjectRequest) -> list[InjectGroup]: ...
    async def page(self, p: Principal, req: PageRequest) -> WriteResponse: ...
    async def stamp(self, p: Principal, req: StampRequest) -> int: ...
    async def upload(self, p: Principal, page: str, name: str, data: bytes, mime: str | None) -> WriteResponse: ...
    async def file(self, p: Principal, ref: str) -> Download | None: ...
    async def rules(self, p: Principal) -> list[Rule]: ...
    async def drafts(self, p: Principal, session: str | None, agent: str | None) -> list[Draft]: ...
    async def changesets(self, p: Principal, limit: int) -> list[ChangesetOut]: ...
    async def session_op(self, p: Principal, op: str, session: str, refs: Sequence[str] = ()) -> dict[str, Any]: ...
    async def changes(self, p: Principal, before: int | None, limit: int) -> list[Change]: ...
    async def archived(self, p: Principal) -> list[Archived]: ...
    async def graph(self, p: Principal, project: str) -> Graph: ...


@dataclass
class Download:
    name: str
    mime: str
    data: bytes


def _attachment(req: PageRequest) -> tuple[str, bytes, str | None]:
    """A local file to attach: its name, bytes and type."""
    try:
        file, data = files.read(req.path or "")
    except files.Refused as exc:
        raise write.WriteError(str(exc), exc.code) from exc
    return req.name or file.name, data, req.mime or mimetypes.guess_type(file.name)[0]


EVERYTHING = "all"  # a graph of every readable project, in place of one project's ref


class SqlStore:
    def __init__(self, engine: AsyncEngine, alias: str, quota: int | None = None, blobs: Blobs | None = None) -> None:
        self.quota, self.blobs = quota, blobs
        self.engine, self.alias = engine, alias
        self.on_change: Callable[[], None] = lambda: None

    async def _paths(self, conn: AsyncConnection, scope: Scope, req: M) -> M:
        data = req.model_dump()
        fixed = await self._resolve(conn, scope, data)
        return req if fixed == data else type(req).model_validate(fixed)

    async def _resolve(self, conn: AsyncConnection, scope: Scope, value: Any, is_ref: bool = False) -> Any:
        if isinstance(value, dict):
            return {k: await self._resolve(conn, scope, v, k in REF_KEYS) for k, v in value.items()}
        if isinstance(value, list):
            return [await self._resolve(conn, scope, v, is_ref) for v in value]
        if not is_ref or not isinstance(value, str) or not (m := _PATH_REF.match(value.strip())) or m[1] != self.alias:
            return value
        pid = (await conn.execute(select(projects.c.id).join(teams, teams.c.id == projects.c.team_id).where(
            teams.c.slug == m[2], projects.c.slug == m[3],
            projects.c.id.in_(scope.readable) | projects.c.team_id.in_(scope.admin_teams)))).scalar_one_or_none()
        if pid is None or not m[4]:
            return value if pid is None else f"{self.alias}:p{pid}"
        node = (await conn.execute(select(nodes.c.id).where(nodes.c.project_id == pid,
                                                            nodes.c.path == m[4][1:]))).scalar_one_or_none()
        return f"{self.alias}:n{node}" if node else value

    def _ref(self, ref: str, kinds: str) -> Ref:
        parsed = parse(ref, kinds)
        if parsed.store != self.alias:
            raise RefError(f"{ref} belongs to store {parsed.store!r}, not {self.alias!r}")
        return parsed

    def _bare(self, refs: Sequence[str]) -> list[str]:  # as the change log keeps them, without the store
        return [str(self._ref(r, "en"))[len(self.alias) + 1:] for r in refs]

    async def _within(self, conn: AsyncConnection, scope: Scope, req: SearchRequest) -> Within | None:
        if not req.within:
            return None
        r = self._ref(req.within, "np")
        if r.kind == "p":
            scope.require_read(r.id)
            return Within(r.id)
        node = await write.get_node(conn, scope, r.id)
        return Within(node.project_id, node.path, req.nested)

    async def search(self, p: Principal, req: SearchRequest) -> SearchResponse:
        async with self.engine.connect() as conn:
            scope = await scope_for(conn, p)
            req = await self._paths(conn, scope, req)
            pids, within = sorted(scope.readable), await self._within(conn, scope, req)
            types: list[str] = list(req.types or [])
            if not req.concepts and not req.pattern:
                rows, total = await listing(conn, pids, types=types, within=within, drafts=req.drafts,
                                            offset=req.offset, limit=req.limit)
                return SearchResponse(hits=[], mode="list", total=total, offset=req.offset, listed=[Listed(
                    store=self.alias, ref=f"{self.alias}:e{r.id}", type=r.type, title=r.title,
                    node_ref=f"{self.alias}:n{r.node_id}", node_title=r.node_title, path=r.path) for r in rows])
            if req.pattern:
                matches = await grep(conn, req.pattern, req.regex, pids, types=types, within=within, limit=req.limit,
                                     drafts=req.drafts)
                return SearchResponse(hits=[], mode="grep", grep=[GrepHit(
                    ref=f"{self.alias}:e{m.id}", type=m.type, title=m.title, node_ref=f"{self.alias}:n{m.node_id}",
                    path=m.path, lines=m.lines) for m in matches])
            found = await search(conn, parse_concepts(req.concepts), pids, types=types, within=within,
                                 limit=req.limit, drafts=req.drafts)
        nodes_out = [NodeHitOut(store=self.alias, ref=f"{self.alias}:n{n.id}", title=n.title, summary=n.summary,
                                path=n.path, team=n.team, project=n.project, matched=n.matched, features=n.features)
                     for n in found.nodes]
        return SearchResponse(hits=[self._hit(h) for h in found.hits], nodes=nodes_out, common_only=found.common_only)

    def _hit(self, h: Hit) -> HitOut:
        return HitOut(store=self.alias, ref=f"{self.alias}:e{h.id}", type=h.type, title=h.title,
                      verified_at=h.verified_at, node_ref=f"{self.alias}:n{h.node_id}", node_title=h.node_title,
                      node_summary=h.node_summary, node_path=h.node_path, team=h.team, project=h.project,
                      matched=h.matched, features=h.features, provenance=h.provenance)

    async def get(self, p: Principal, req: GetRequest) -> GetResponse:
        async with self.engine.connect() as conn:
            scope = await scope_for(conn, p)
            req = await self._paths(conn, scope, req)
            items = []
            for ref in req.refs:
                try:
                    item = await self._get_one(conn, scope, self._ref(ref, "enp"), req.history)
                    items.append(_window(item, req.offset, req.limit))
                except (NotFound, RefError):
                    items.append(Item(ref=ref, status="not_found"))
        return GetResponse(items=items)

    async def _get_one(self, conn: AsyncConnection, scope: Scope, r: Ref, history: bool) -> Item:
        ref = str(r)
        if r.kind == "p":
            scope.require_read(r.id)
            project = (await conn.execute(select(projects.c.name).where(projects.c.id == r.id))).one()
            children = await self._children(conn, r.id, None)
            return Item(ref=ref, status="ok", title=project.name, children=children)
        if r.kind == "n":
            node = await write.get_node(conn, scope, r.id)
            if not node.is_searchable:
                return await self._tombstone(conn, ref, node)
            kids = await self._children(conn, node.project_id, node.id)
            rows = (await conn.execute(select(entries.c.id, entries.c.type, entries.c.title, entries.c.meta,
                                              entries.c.draft).where(
                entries.c.node_id == node.id, entries.c.is_searchable).order_by(entries.c.id))).all()
            rows = sorted(rows, key=lambda e: (PAGE_TYPES.index(e.type) if e.type in PAGE_TYPES else len(PAGE_TYPES),
                                               write.position(e.meta, e.id), e.id))
            out, back = await views.links_of(conn, scope, self.alias, "n", node.id)
            return Item(ref=ref, status="ok", title=node.title, summary=node.summary, keywords=node.keywords,
                        path=node.path, rev=node.rev, inject=node.inject, binds=node.binds or [], children=kids,
                        links=out, linked_from=back,
                        entries=[Brief(ref=f"{self.alias}:e{e.id}", type=e.type, title=e.title, draft=e.draft,
                                       state=(e.meta or {}).get("state")) for e in rows[:MAX_CHILDREN]],
                        counts={"entries": len(rows), "children": len(kids)})
        entry, node = await write.get_entry(conn, scope, r.id)
        if not entry.is_searchable:
            return await self._tombstone(conn, ref, entry)
        revisions = []
        if history:
            revs = await conn.execute(select(entry_revisions).where(entry_revisions.c.entry_id == r.id)
                                      .order_by(entry_revisions.c.rev.desc()))
            revisions = [Revision(rev=v.rev, title=v.title, body=v.body, at=str(v.at)[:19]) for v in revs]
        out, back = await views.links_of(conn, scope, self.alias, "e", entry.id)
        meta = dict(entry.meta or {})
        if self.blobs and meta.get("sha256") and (path := self.blobs.path(meta["sha256"])):
            meta["file"] = str(path)
        return Item(ref=ref, status="ok", type=entry.type, title=entry.title, body=entry.body,
                    keywords=entry.keywords, rev=entry.rev, inject=entry.inject, meta=meta,
                    provenance=provenance(entry.draft, entry.reviewed_at),
                    verified_at=str(entry.verified_at)[:10], node_ref=f"{self.alias}:n{node.id}", path=node.path,
                    history=revisions, links=out, linked_from=back)

    async def _tombstone(self, conn: AsyncConnection, ref: str, row: Any) -> Item:
        if row.archived_at is None:
            return Item(ref=ref, status="archived", tombstone=f"{ref} — inside an archived node")
        who = (await conn.execute(select(users.c.email).where(users.c.id == row.archived_by))).scalar_one_or_none()
        return Item(ref=ref, status="archived",
                    tombstone=f"{ref} — archived {str(row.archived_at)[:10]} by {(who or '?').split('@')[0]}")

    async def _children(self, conn: AsyncConnection, project_id: int, parent: int | None) -> list[Brief]:
        q = select(nodes.c.id, nodes.c.title, nodes.c.summary).where(
            nodes.c.project_id == project_id, nodes.c.is_searchable,
            nodes.c.parent_id.is_(None) if parent is None else nodes.c.parent_id == parent,
        ).order_by(nodes.c.path).limit(MAX_CHILDREN)
        return [Brief(ref=f"{self.alias}:n{n.id}", title=n.title, summary=_line(n.summary))
                for n in await conn.execute(q)]

    async def map(self, p: Principal, req: MapRequest) -> MapResponse:
        async with self.engine.connect() as conn:
            scope = await scope_for(conn, p)
            req = await self._paths(conn, scope, req)
            email = (await conn.execute(select(users.c.email).where(users.c.id == p.user_id))).scalar_one()
            root = self._ref(req.root, "np") if req.root else None
            pids = sorted(scope.readable)
            if root and root.kind == "p":
                scope.require_read(root.id)
                pids = [root.id]
            root_node = await write.get_node(conn, scope, root.id) if root and root.kind == "n" else None
            if root_node:
                pids = [root_node.project_id]
            proj_rows = (await conn.execute(select(projects.c.id, projects.c.name, teams.c.slug).join(
                teams, teams.c.id == projects.c.team_id).where(projects.c.id.in_(pids)).order_by(
                teams.c.slug, projects.c.slug))).all() if pids else []
            out = []
            for pr in proj_rows:
                role = "admin" if scope.is_team_admin(scope.project_team[pr.id]) else (
                    "write" if pr.id in scope.writable else "read")
                tree = await self._tree(conn, pr.id, root_node, req.depth, (req.filter or "").lower())
                out.append(MapProject(ref=f"{self.alias}:p{pr.id}", team=pr.slug, name=pr.name, role=role, nodes=tree))
        return MapResponse(stores=[MapStore(store=self.alias, user=email, projects=out)])

    async def _tree(self, conn: AsyncConnection, project_id: int, root: Any, depth: int, flt: str) -> list[MapNode]:
        q = select(nodes.c.id, nodes.c.parent_id, nodes.c.title, nodes.c.summary, nodes.c.depth, nodes.c.path,
                   nodes.c.inject, nodes.c.binds).where(
            nodes.c.project_id == project_id, nodes.c.is_searchable)
        base = 0
        if root is not None:
            q = q.where((nodes.c.path == root.path) | nodes.c.path.startswith(f"{root.path}/", autoescape=True))
            base = root.depth - 1
        q = q.where(nodes.c.depth <= base + depth).order_by(nodes.c.path)
        rows = (await conn.execute(q)).all()
        counts: dict[int, int] = dict((await conn.execute(select(entries.c.node_id, func.count()).where(
            entries.c.node_id.in_([r.id for r in rows]), entries.c.is_searchable).group_by(entries.c.node_id)
        )).all()) if rows else {}
        built = {r.id: MapNode(ref=f"{self.alias}:n{r.id}", title=r.title, summary=_line(r.summary),
                               entries=counts.get(r.id, 0), inject=r.inject, binds=r.binds or []) for r in rows}
        top = []
        for r in rows:
            node = built[r.id]
            if r.parent_id in built:
                built[r.parent_id].children.append(node)
            else:
                top.append(node)
        if flt:
            top = [n for n in top if _keep(n, flt)]
        return top

    async def write(self, p: Principal, req: WriteRequest) -> WriteResponse:
        async def work(conn: AsyncConnection, scope: Scope) -> WriteResponse:
            return await self._write(conn, scope, await self._paths(conn, scope, req))

        result: WriteResponse = await self._writing(p, work, req.op_id)
        return result

    async def _write(self, conn: AsyncConnection, scope: Scope, req: WriteRequest) -> WriteResponse:
        distinct = [self._ref(r, "e").id for r in req.distinct_from]
        target = self._ref(req.ref, "en") if req.ref else None
        node = self._ref(req.node, "n").id if req.node else None
        project = self._ref(req.project, "p").id if req.project else None

        def need_target(kinds: str) -> Ref:
            if target is None or target.kind not in kinds:
                raise write.WriteError(f"{req.op} needs ref: " + " or ".join(f"<store>:{k}<id>" for k in kinds))
            return target

        if req.op == "add":
            if node is None or req.entry is None:
                raise write.WriteError("add needs node and entry")
            new_id = await write.add_entry(conn, scope, node, req.entry, distinct, self._links(req.entry))
            return WriteResponse(ok=True, ref=f"{self.alias}:e{new_id}", rev=1, message="added")
        if req.op == "update":
            t = need_target("e")
            fields = req.entry or EntryFields()
            rev = await write.update_entry(conn, scope, t.id, req.base_revision, fields, distinct, self._links(fields))
            return WriteResponse(ok=True, ref=str(t), rev=rev, message="updated")
        if req.op in ("archive", "unarchive"):
            t = need_target("en")
            await write.archive(conn, scope, t.kind, t.id, req.reason, restore=req.op == "unarchive")
            return WriteResponse(ok=True, ref=str(t), message=f"{req.op}d")
        if req.op == "verify":
            t = need_target("e")
            await write.verify_entry(conn, scope, t.id)
            return WriteResponse(ok=True, ref=str(t), message="verified")
        if req.op == "promote":
            t = need_target("e")
            promoted = await write.promote(conn, scope, t.id)
            return WriteResponse(ok=True, ref=str(t), message="promoted" if promoted else "not a draft")
        if req.op == "move":
            t = need_target("en")
            await write.move(conn, scope, t.kind, t.id, node, project)
            return WriteResponse(ok=True, ref=str(t), message="moved")
        if req.op == "create_node":
            node_fields = req.node_fields or NodeFields()
            new_id = await write.create_node(conn, scope, project, node, node_fields, self._links(node_fields))
            return WriteResponse(ok=True, ref=f"{self.alias}:n{new_id}", rev=1, message="created")
        t = need_target("n")
        node_fields = req.node_fields or NodeFields()
        rev = await write.update_node(conn, scope, t.id, req.base_revision, node_fields,
                                      self._links(node_fields))
        return WriteResponse(ok=True, ref=str(t), rev=rev, message="updated")

    async def admin(self, p: Principal, req: AdminRequest) -> AdminResponse:
        async with self.engine.begin() as conn:
            scope = await scope_for(conn, p)
            req = await self._paths(conn, scope, req)
            ref = req.args.get("ref") if req.op == "purge_entry" and self.blobs else None
            purged = await pages.file_shas(conn, self._ref(ref, "e").id) if ref else set()
            result = await admin.run(conn, scope, self.alias, req.op, req.args)
            gone = await pages.unreferenced(conn, purged)
        if self.blobs:  # purges are for leaked secrets: their files go too
            for sha in gone:
                await self.blobs.delete(sha)
        self.on_change()
        return AdminResponse(result=result)

    async def inject(self, p: Principal, req: InjectRequest) -> list[InjectGroup]:
        async with self.engine.connect() as conn:
            scope = await scope_for(conn, p)
            return await inject.collect(conn, self.alias, sorted(scope.readable), req.remote, req.audience,
                                        req.area_only)

    async def _writing(self, p: Principal, work: Callable[[AsyncConnection, Scope], Any],
                       op_id: str | None = None) -> Any:
        async with self.engine.begin() as conn:
            scope = await scope_for(conn, p)
            # Exact quotas, and a retry that overlaps its first attempt waits for it here, then replays its result.
            await write.lock_writer(conn, p.user_id)
            done = op_id and (await conn.execute(select(write_ops.c.result).where(
                write_ops.c.user_id == p.user_id, write_ops.c.op_id == op_id))).scalar_one_or_none()
            if done:
                return WriteResponse.model_validate(done)
            if self.quota:
                await write.check_quota(conn, p.user_id, self.quota)
            try:
                result = await work(conn, scope)
            except write.WriteError as exc:
                for d in exc.duplicates:
                    d.ref = f"{self.alias}:{d.ref}"
                raise
            if op_id:
                await conn.execute(write_ops.insert().values(user_id=p.user_id, op_id=op_id, at=write.now(),
                                                             result=result.model_dump()))
        self.on_change()
        return result

    async def page(self, p: Principal, req: PageRequest) -> WriteResponse:
        async def work(conn: AsyncConnection, scope: Scope) -> WriteResponse:
            r = await self._paths(conn, scope, req)
            page = self._ref(r.page, "np") if r.page else None
            node_id = page.id if page and page.kind == "n" else None
            target = self._ref(r.ref, "e").id if r.ref else None
            if r.op == "create":
                if not r.title or page is None:
                    raise write.WriteError("create needs title and page (the parent page, or a project)")
                slug = r.slug or write.slugify(r.title)
                new = await pages.create(conn, scope, page.id if page.kind == "p" else None, node_id,
                                         NodeFields(slug=slug, title=r.title, summary=r.summary or ""), r.content or "")
                return WriteResponse(ok=True, ref=f"{self.alias}:n{new}", rev=1, message="created")
            if r.op == "edit":
                if target is None or r.old is None or r.new is None:
                    raise write.WriteError("edit needs ref, old and new")
                rev = await pages.edit(conn, scope, target, r.old, r.new, r.base_revision)
                return WriteResponse(ok=True, ref=f"{self.alias}:e{target}", rev=rev, message="edited")
            if r.op == "set_status":
                item, rev = await pages.set_status(conn, scope, node_id, target, r.text, r.state)
                return WriteResponse(ok=True, ref=f"{self.alias}:e{item}", rev=rev, message="status set")
            if node_id is None:
                raise write.WriteError(f"{r.op} needs page: a page ref (<store>:n<id>)")
            if r.op == "add_section":
                if not r.heading:
                    raise write.WriteError("add_section needs heading")
                after = self._ref(r.after, "e").id if r.after else None
                new = await pages.add_section(conn, scope, node_id, r.heading, r.body or "", after)
                return WriteResponse(ok=True, ref=f"{self.alias}:e{new}", rev=1, message="added")
            item, rev = await pages.attach(conn, scope, node_id, name=r.name or str(r.url), url=r.url, mime=r.mime,
                                           body=r.text or "", stored=None)
            return WriteResponse(ok=True, ref=f"{self.alias}:e{item}", rev=rev, message="attached")

        if req.op == "attach" and req.path:
            if not isinstance(self.blobs, FolderBlobs):
                raise write.WriteError(f"this Cairn server isn't on your machine, so it can't read {req.path}: run "
                                       f"`cairn attach {req.page} {req.path}` to upload it", "unsupported")
            return await self.upload(p, req.page or "", *_attachment(req), req.text)
        result: WriteResponse = await self._writing(p, work)
        return result

    async def upload(self, p: Principal, page: str, name: str, data: bytes, mime: str | None,
                     text: str | None = None) -> WriteResponse:
        if self.blobs is None:
            raise write.WriteError(f"store {self.alias} keeps no files: attach a url, with text", "unsupported")
        async with self.engine.connect() as conn:  # before the file is kept: a reader's upload leaves nothing behind
            scope = await scope_for(conn, p)
            target = await self._paths(conn, scope, PageRequest(op="attach", page=page, name=name))
            scope.require_write((await write.get_node(conn, scope, self._ref(str(target.page), "n").id)).project_id)
        sha = hashlib.sha256(data).hexdigest()
        await self.blobs.put(sha, data)  # named by its hash, so a write failing below leaves one unused file at most
        mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
        body = text if text is not None else await asyncio.to_thread(pages.extract, data, Path(name).suffix, mime)

        async def work(conn: AsyncConnection, scope: Scope) -> WriteResponse:
            r = await self._paths(conn, scope, PageRequest(op="attach", page=page, name=name))
            node = self._ref(str(r.page), "n").id
            item, rev = await pages.attach(conn, scope, node, name=name, url=None, mime=mime, body=body,
                                           stored=(sha, len(data)))
            return WriteResponse(ok=True, ref=f"{self.alias}:e{item}", rev=rev, message="attached")

        result: WriteResponse = await self._writing(p, work)
        return result

    async def file(self, p: Principal, ref: str) -> Download | None:
        [item] = (await self.get(p, GetRequest(refs=[ref]))).items
        sha = (item.meta or {}).get("sha256") if item.status == "ok" else None
        data = await self.blobs.get(sha) if self.blobs and sha else None
        return None if data is None else Download(item.meta["name"], item.meta.get("mime") or "", data)

    async def stamp(self, p: Principal, req: StampRequest) -> int:
        refs = self._bare(req.refs)
        count: int = await self._writing(p, lambda conn, scope: sessions.stamp(conn, scope, refs, req.session,
                                                                               req.agent))
        return count

    async def rules(self, p: Principal) -> list[Rule]:
        async with self.engine.connect() as conn:
            scope = await scope_for(conn, p)
            rows = (await conn.execute(select(entries).where(
                entries.c.type == "rule", entries.c.is_searchable, entries.c.project_id.in_(sorted(scope.readable)))
                .order_by(entries.c.node_id, entries.c.id))).all()
        return [Rule(ref=f"{self.alias}:e{r.id}", title=r.title, body=r.body, page=f"{self.alias}:n{r.node_id}",
                     audience=(r.meta or {}).get("audience", "all"), actions=(r.meta or {}).get("actions", []),
                     provenance=provenance(r.draft, r.reviewed_at), verified_at=str(r.verified_at)[:10])
                for r in rows]

    async def changesets(self, p: Principal, limit: int) -> list[ChangesetOut]:
        async with self.engine.connect() as conn:
            return await sessions.changesets(conn, await scope_for(conn, p), self.alias, limit)

    async def drafts(self, p: Principal, session: str | None, agent: str | None) -> list[Draft]:
        async with self.engine.connect() as conn:
            return await sessions.drafts(conn, await scope_for(conn, p), self.alias, session, agent)

    async def session_op(self, p: Principal, op: str, session: str, refs: Sequence[str] = ()) -> dict[str, Any]:
        if op == "review":
            bare = self._bare(refs)
            count = await self._writing(p, lambda conn, scope: sessions.review(conn, scope, session, bare))
            return {"reviewed": count}
        result: dict[str, Any] = await self._writing(
            p, lambda conn, scope: sessions.revert(conn, scope, self.alias, session))
        return result

    async def changes(self, p: Principal, before: int | None, limit: int) -> list[Change]:
        async with self.engine.connect() as conn:
            return await views.changes(conn, await scope_for(conn, p), self.alias, before, limit)

    async def archived(self, p: Principal) -> list[Archived]:
        async with self.engine.connect() as conn:
            return await views.archived(conn, await scope_for(conn, p), self.alias)

    async def graph(self, p: Principal, project: str) -> Graph:
        async with self.engine.connect() as conn:
            scope = await scope_for(conn, p)
            if project in ("", EVERYTHING):
                return await views.graph(conn, scope, self.alias, None)
            ref = self._ref(await self._resolve(conn, scope, project, True), "p")
            return await views.graph(conn, scope, self.alias, ref.id)

    def _links(self, fields: EntryFields | NodeFields) -> Links:
        if fields.links is None and fields.unlink is None:
            return None
        return ([(r.kind, r.id, link.reason) for link in fields.links or [] for r in [self._ref(link.to, "en")]],
                [(r.kind, r.id) for r in (self._ref(ref, "en") for ref in fields.unlink or [])])


def _merge_key(features: tuple[int, ...], order: int, ref: str) -> tuple[int, ...]:
    c, e, s, v, depth = features
    return (-c, -e, -s, -v, -depth, order, -int(ref.rsplit(":", 1)[1][1:]))


def _window(item: Item, offset: int, limit: int | None) -> Item:
    if item.body is None or (offset == 1 and limit is None):
        return item
    lines = item.body.split("\n")
    item.body = "\n".join(lines[offset - 1:offset - 1 + limit if limit else None])
    item.lines, item.offset = len(lines), offset
    return item


def _keep(node: MapNode, flt: str) -> bool:
    node.children = [c for c in node.children if _keep(c, flt)]
    return flt in node.title.lower() or flt in node.summary.lower() or bool(node.children)


class RemoteStore:
    def __init__(self, url: str, api_key: str, alias: str, timeout: float = 1.5) -> None:
        self.alias = alias
        self.client = httpx.AsyncClient(base_url=url.rstrip("/") + "/api/v1", timeout=timeout,
                                        headers={"Authorization": f"Bearer {api_key}"})

    async def _send(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            resp = await self.client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise StoreUnavailable(self.alias) from exc
        if resp.status_code >= 500:
            raise StoreUnavailable(self.alias)
        if resp.status_code >= 400:
            raise RemoteError(resp.status_code, resp.json())
        return resp

    async def _post(self, path: str, body: Any, timeout: float | None = None) -> Any:
        return (await self._send("POST", path, json=body.model_dump(exclude_none=True),
                                 timeout=timeout or httpx.USE_CLIENT_DEFAULT)).json()

    async def search(self, p: Principal, req: SearchRequest) -> SearchResponse:
        return SearchResponse.model_validate(await self._post("/search", req.model_copy(update={"stores": None})))

    async def get(self, p: Principal, req: GetRequest) -> GetResponse:
        return GetResponse.model_validate(await self._post("/get", req, timeout=10))

    async def map(self, p: Principal, req: MapRequest) -> MapResponse:
        return MapResponse.model_validate(await self._post("/map", req.model_copy(update={"store": None}), 10))

    async def write(self, p: Principal, req: WriteRequest) -> WriteResponse:
        req = req.model_copy(update={"op_id": req.op_id or secrets.token_hex(16)})
        try:
            return WriteResponse.model_validate(await self._post("/write", req, timeout=15))
        except StoreUnavailable:  # the op_id makes the retry safe if the first attempt landed
            return WriteResponse.model_validate(await self._post("/write", req, timeout=15))

    async def admin(self, p: Principal, req: AdminRequest) -> AdminResponse:
        return AdminResponse.model_validate(await self._post("/admin", req.model_copy(update={"store": None}), 15))

    async def inject(self, p: Principal, req: InjectRequest) -> list[InjectGroup]:
        from ..models import InjectResponse  # noqa: PLC0415

        # The local server splits every store's pages into the start hooks, so ask for them all.
        data = await self._post("/inject", req.model_copy(update={"render": False, "part": None, "only": None}))
        return InjectResponse.model_validate(data).groups

    async def page(self, p: Principal, req: PageRequest) -> WriteResponse:
        if req.op == "attach" and req.path:  # the page tool runs unprompted, so a local file leaves only by the CLI
            raise write.WriteError(f"{req.page} is on a team store: upload a local file to it yourself with `cairn "
                                   f"attach {req.page} {req.path}`, or attach a url", "unsupported")
        return WriteResponse.model_validate(await self._post("/page", req, timeout=30))

    async def upload(self, p: Principal, page: str, name: str, data: bytes, mime: str | None) -> WriteResponse:
        params = {k: v for k, v in {"page": page, "name": name, "mime": mime}.items() if v}
        return WriteResponse.model_validate((await self._send(
            "POST", "/files", params=params, content=data, timeout=120,
            headers={"Content-Type": "application/octet-stream"})).json())

    async def file(self, p: Principal, ref: str) -> Download | None:
        try:
            resp = await self._send("GET", f"/files/{ref}", timeout=120)
        except RemoteError as exc:
            if exc.status == 404:
                return None
            raise
        return Download(unquote(resp.headers.get("x-cairn-name", ref)), resp.headers.get("content-type", ""),
                        resp.content)

    async def stamp(self, p: Principal, req: StampRequest) -> int:
        return int((await self._post("/stamp", req))["stamped"])

    async def rules(self, p: Principal) -> list[Rule]:
        return [Rule.model_validate(a) for a in await self._get("/rules")]

    async def drafts(self, p: Principal, session: str | None, agent: str | None) -> list[Draft]:
        return [Draft.model_validate(d) for d in await self._get("/drafts", session=session, agent=agent)]

    async def changesets(self, p: Principal, limit: int) -> list[ChangesetOut]:
        return [ChangesetOut.model_validate(c) for c in await self._get("/changesets", limit=limit)]

    async def session_op(self, p: Principal, op: str, session: str, refs: Sequence[str] = ()) -> dict[str, Any]:
        req = SessionOp(session=session, refs=list(refs))
        result: dict[str, Any] = await self._post(f"/changesets/{op}", req, timeout=30)
        return result

    async def _get(self, path: str, **params: Any) -> Any:
        return (await self._send("GET", path, params={k: v for k, v in params.items() if v is not None},
                                 timeout=10)).json()

    async def changes(self, p: Principal, before: int | None, limit: int) -> list[Change]:
        return [Change.model_validate(c) for c in await self._get("/changes", before=before, limit=limit)]

    async def archived(self, p: Principal) -> list[Archived]:
        return [Archived.model_validate(a) for a in await self._get("/archived")]

    async def graph(self, p: Principal, project: str) -> Graph:
        return Graph.model_validate(await self._get("/graph", project=project))

    async def aclose(self) -> None:
        await self.client.aclose()


class Federation:
    def __init__(self, stores: list[Store]) -> None:
        self.stores = stores

    def _pick(self, alias: str | None) -> Store:
        if alias is None:
            if len(self.stores) == 1:
                return self.stores[0]
            raise RefError(f"several stores ({', '.join(s.alias for s in self.stores)}): say which with store")
        for s in self.stores:
            if s.alias == alias:
                return s
        raise RefError(f"no store {alias!r}; stores: {', '.join(s.alias for s in self.stores)}")

    async def search(self, p: Principal, req: SearchRequest) -> SearchResponse:
        only = [req.within.split(":", 1)[0]] if req.within else req.stores
        targets = [s for s in self.stores if not only or s.alias in only]
        if not req.concepts and not req.pattern:
            return await self._listing(p, req, targets)
        results = await asyncio.gather(*(s.search(p, req) for s in targets), return_exceptions=True)
        hits: list[tuple[tuple[int, ...], HitOut]] = []
        found: list[tuple[tuple[int, ...], NodeHitOut]] = []
        grepped: list[GrepHit] = []
        unreachable, common_only = [], False
        for order, (store, res) in enumerate(zip(targets, results, strict=True)):
            if isinstance(res, BaseException):
                if len(targets) == 1 or not isinstance(res, StoreUnavailable | RemoteError):
                    raise res
                unreachable.append(_why(store, res))
                continue
            hits += [(_merge_key(h.features, order, h.ref), h) for h in res.hits]
            found += [(_merge_key(n.features, order, n.ref), n) for n in res.nodes]
            grepped += res.grep
            common_only |= res.common_only
        hits.sort(key=lambda pair: pair[0])
        found.sort(key=lambda pair: pair[0])
        top = hits[0][1].features[0] if hits else 1  # each store compares its nodes with its own top hit only
        nodes_out = [n for _, n in found if n.features[0] >= top][:NODE_LIMIT]
        if req.pattern:  # each store's grep is newest first; the personal store's come first
            return SearchResponse(hits=[], grep=grepped[: req.limit], mode="grep", unreachable=unreachable)
        return SearchResponse(hits=[h for _, h in hits[: req.limit]], nodes=nodes_out, common_only=common_only,
                              unreachable=unreachable)

    async def _listing(self, p: Principal, req: SearchRequest, targets: list[Store]) -> SearchResponse:
        # One listing across stores in their order: an offset skips through them in turn, the total sums them.
        skip, total = req.offset, 0
        listed: list[Listed] = []
        unreachable: list[str] = []
        for store in targets:
            want = req.limit - len(listed)
            try:
                res = await store.search(p, req.model_copy(update={"offset": skip, "limit": max(want, 1)}))
            except (StoreUnavailable, RemoteError) as exc:
                if len(targets) == 1:
                    raise
                unreachable.append(_why(store, exc))
                continue
            listed += res.listed[:want] if want > 0 else []
            total += res.total
            skip = max(0, skip - res.total)
        return SearchResponse(hits=[], mode="list", listed=listed, total=total, offset=req.offset,
                              unreachable=unreachable)

    async def get(self, p: Principal, req: GetRequest) -> GetResponse:
        wanted = [_canonical(r) for r in req.refs]
        by_store: dict[str, list[str]] = {}
        for ref in wanted:
            by_store.setdefault(ref.split(":", 1)[0], []).append(ref)
        found: dict[str, Item] = {}
        unreachable = []
        for alias, refs in by_store.items():
            try:
                res = await self._pick(alias).get(p, GetRequest(refs=refs, history=req.history))
                found |= dict(zip(refs, res.items, strict=False))  # by position: a path comes back as its canonical ref
            except RefError:
                found |= {r: Item(ref=r, status="not_found") for r in refs}
            except (StoreUnavailable, RemoteError) as exc:
                unreachable.append(_why(self._pick(alias), exc))
        return GetResponse(items=[found[r] for r in wanted if r in found], unreachable=unreachable)

    async def map(self, p: Principal, req: MapRequest) -> MapResponse:
        alias = req.store or (req.root.split(":", 1)[0] if req.root else None)
        targets = [self._pick(alias)] if alias else self.stores
        out = MapResponse(stores=[])
        for store in targets:
            try:
                res = await store.map(p, req)
                out.stores += res.stores
            except (StoreUnavailable, RemoteError) as exc:
                if len(targets) == 1:
                    raise
                out.unreachable.append(_why(store, exc))
        return out

    async def write(self, p: Principal, req: WriteRequest) -> WriteResponse:
        anchor = req.ref or req.node or req.project
        return await self._pick(anchor.split(":", 1)[0] if anchor else None).write(p, req)

    async def admin(self, p: Principal, req: AdminRequest) -> AdminResponse:
        ref = req.args.get("ref") or req.args.get("project")
        ref_store = str(ref).split(":", 1)[0] if ref else None
        if req.store and ref_store and req.store != ref_store:
            raise RefError(f"{ref} belongs to store {ref_store!r}, not {req.store!r}")
        return await self._pick(req.store or ref_store).admin(p, req)

    async def changes(self, p: Principal, store: str | None, before: int | None, limit: int) -> list[Change]:
        return await self._pick(store).changes(p, before, limit)

    async def archived(self, p: Principal, store: str | None) -> list[Archived]:
        return await self._pick(store).archived(p)

    async def graph(self, p: Principal, project: str) -> Graph:
        if project not in ("", EVERYTHING):
            return await self._pick(project.split(":", 1)[0]).graph(p, project)
        results = await asyncio.gather(*(s.graph(p, EVERYTHING) for s in self.stores), return_exceptions=True)
        parts = [g for g in results if isinstance(g, Graph)]
        return Graph(nodes=[n for g in parts for n in g.nodes], edges=[e for g in parts for e in g.edges])

    async def page(self, p: Principal, req: PageRequest) -> WriteResponse:
        anchor = req.page or req.ref
        return await self._pick(anchor.split(":", 1)[0] if anchor else None).page(p, req)

    async def upload(self, p: Principal, page: str, name: str, data: bytes, mime: str | None) -> WriteResponse:
        return await self._pick(page.split(":", 1)[0]).upload(p, page, name, data, mime)

    async def file(self, p: Principal, ref: str) -> Download | None:
        return await self._pick(ref.split(":", 1)[0]).file(p, ref)

    async def stamp(self, p: Principal, req: StampRequest) -> int:
        by_store: dict[str, list[str]] = {}
        for ref in req.refs:
            by_store.setdefault(ref.split(":", 1)[0], []).append(ref)
        counts = [await self._pick(alias).stamp(p, req.model_copy(update={"refs": refs}))
                  for alias, refs in by_store.items()]
        return sum(counts)

    async def rules(self, p: Principal) -> list[Rule]:
        results = await asyncio.gather(*(s.rules(p) for s in self.stores), return_exceptions=True)
        return [a for res in results if not isinstance(res, BaseException) for a in res]

    async def drafts(self, p: Principal, session: str | None, agent: str | None) -> list[Draft]:
        results = await asyncio.gather(*(s.drafts(p, session, agent) for s in self.stores), return_exceptions=True)
        return [d for res in results if not isinstance(res, BaseException) for d in res]

    async def changesets(self, p: Principal, store: str | None, limit: int) -> list[ChangesetOut]:
        return await self._pick(store).changesets(p, limit)

    async def session_op(self, p: Principal, op: str, req: SessionOp) -> dict[str, Any]:
        return await self._pick(req.store).session_op(p, op, req.session, req.refs)

    async def inject(self, p: Principal, req: InjectRequest) -> tuple[list[InjectGroup], list[str]]:
        results = await asyncio.gather(*(s.inject(p, req) for s in self.stores), return_exceptions=True)
        groups: list[InjectGroup] = []
        unreachable = []
        for store, res in zip(self.stores, results, strict=True):
            if isinstance(res, BaseException):
                if not isinstance(res, StoreUnavailable | RemoteError):
                    raise res
                unreachable.append(_why(store, res))
            else:
                groups += res
        return groups, unreachable


def _why(store: Store, exc: BaseException) -> str:
    code = exc.body.get("code") if isinstance(exc, RemoteError) else None
    return f"{store.alias} ({code})" if code else store.alias


def _canonical(ref: str) -> str:
    try:
        return str(parse(ref))
    except RefError:
        return ref


__all__ = ["Federation", "RemoteError", "RemoteStore", "SqlStore", "Store", "StoreUnavailable"]
