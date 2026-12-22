from __future__ import annotations

import re
from collections import Counter
from typing import Any, get_args

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response

from ..core.refs import RefError, parse
from ..core.search import safe_regex
from ..core.store import RemoteError, StoreUnavailable
from ..core.write import WriteError
from ..models import (
    ENTRY_TYPES,
    FACT_TYPES,
    AdminRequest,
    Audience,
    Duplicate,
    EntryFields,
    GetRequest,
    GrepHit,
    HitOut,
    LinkIn,
    MapNode,
    MapProject,
    MapRequest,
    NodeFields,
    PageRequest,
    SearchRequest,
    State,
    WriteRequest,
)
from ..routers.api import attachment, federation
from .base import all_pages, done, form, items, mark, problem, render, user

router = APIRouter(prefix="/ui")


def _kind(ref: str) -> str:
    try:
        return parse(ref).kind
    except RefError:
        return ""


def _split(text: str) -> list[str]:
    return [s.strip() for s in text.split(",") if s.strip()]


def concepts(q: str) -> list[str]:
    q = re.sub(r"\s*\|\s*", "|", q.strip())
    return (_split(q) if "," in q else q.split())[:8]


def _links(f: dict[str, str]) -> dict[str, Any]:
    rows = [LinkIn(to=v.strip(), reason=f.get("reason" + k[2:], ""))
            for k, v in f.items() if k[:2] == "to" and k[2:].isdigit() and v.strip()]
    kept = {link.to for link in rows}
    return {"links": rows or None, "unlink": [v for k, v in f.items() if k[:3] == "was" and v not in kept] or None}


def _entry(f: dict[str, str]) -> EntryFields:
    kind = f.get("type") if f.get("type") in ENTRY_TYPES else None
    extra: dict[str, Any] = {}
    if kind == "rule":
        extra = {"audience": f.get("audience") if f.get("audience") in get_args(Audience) else None,
                 "actions": [a.strip() for a in f.get("actions", "").splitlines() if a.strip()]}
    if kind == "status":
        extra = {"state": f.get("state") if f.get("state") in get_args(State) else None}
    return EntryFields.model_validate({
        "type": kind, "title": f.get("title", ""), "body": f.get("body", ""),
        "keywords": _split(f.get("keywords", "")), **_links(f), **extra})


def _write_request(action: str, ref: str, f: dict[str, str]) -> WriteRequest:
    rev = int(f["base_revision"]) if f.get("base_revision", "").isdigit() else None
    distinct = _split(f.get("distinct_from", ""))
    if action == "add":
        return WriteRequest(op="add", node=ref, entry=_entry(f), distinct_from=distinct)
    if action == "edit":
        return WriteRequest(op="update", ref=ref, base_revision=rev, entry=_entry(f), distinct_from=distinct)
    if action == "update-node":
        fields = NodeFields(title=f.get("title", ""), summary=f.get("summary", ""),
                            keywords=_split(f.get("keywords", "")), **_links(f))
        return WriteRequest(op="update_node", ref=ref, base_revision=rev, node_fields=fields)
    if action in ("archive", "unarchive", "verify", "move", "promote"):
        return WriteRequest.model_validate({"op": action, "ref": ref, "node": f.get("node") or None,
                                            "reason": f.get("reason") or None})
    raise WriteError(f"unknown action {action!r}")


@router.get("/r/{ref}")
async def item_page(request: Request, ref: str) -> Response:
    p = await user(request)
    fed = federation(request)
    try:
        got = await fed.get(p, GetRequest(refs=[ref]))
        if not got.items:
            return render(request, "item.html", ref=ref, item=None,
                          error=f"store {', '.join(got.unreachable)} is unreachable")
        item = got.items[0]
        kind = _kind(item.ref)
        projects: list[MapProject] = []
        if item.status == "ok":
            req = MapRequest(root=item.node_ref or item.ref, depth=3 if kind == "p" else 1)
        elif kind == "n":
            req = MapRequest(root=item.ref, depth=1)
        else:  # an archived entry's project is unknown: offer unarchive to anyone who writes in its store
            req = MapRequest(store=item.ref.split(":")[0], depth=1)
        if item.status != "not_found":
            projects = [pr for s in (await fed.map(p, req)).stores for pr in s.projects]
    except Exception as exc:
        return render(request, "item.html", ref=ref, item=None, error=problem(exc))
    roles = {pr.role for pr in projects}
    extra: dict[str, Any] = {"chain": []}
    if item.status == "ok" and kind != "p":
        found = await fed.map(p, MapRequest(store=item.ref.split(":")[0], depth=8))
        extra["chain"] = next((c for s in found.stores for pr in s.projects
                               if (c := _chain(pr.nodes, item.node_ref or item.ref))), [])
    if item.status == "ok" and kind == "n":
        extra["bodies"] = await items(fed, p, [e.ref for e in item.entries if e.type not in ("status", "artifact")])
    if item.status == "ok" and item.type == "artifact":
        extra["versions"] = (await fed.get(p, GetRequest(refs=[item.ref], history=True))).items[0].history
        extra["page"] = (await items(fed, p, [item.node_ref or ""])).get(item.node_ref or "")
        extra["file"] = bool(item.meta.get("sha256"))
    return render(request, "item.html", ref=item.ref, item=item, kind=kind, types=(*FACT_TYPES, "status"),
                  project=projects[0] if item.status == "ok" and projects else None, pv=mark(item.provenance),
                  writer=bool(roles - {"read"}), admin="admin" in roles, **extra)


def _chain(nodes: list[MapNode], ref: str) -> list[MapNode]:
    for n in nodes:
        if n.ref == ref:
            return [n]
        if below := _chain(n.children, ref):
            return [n, *below]
    return []


@router.get("/r/{ref}/file")
async def download(request: Request, ref: str) -> Response:
    try:
        found = await federation(request).file(await user(request), ref)
    except (RefError, RemoteError, StoreUnavailable):
        found = None
    if found is None:
        return PlainTextResponse("not found (or not visible to you)", status_code=404)
    return attachment(found)


@router.get("/r/{ref}/history")
async def history(request: Request, ref: str) -> Response:
    p = await user(request)
    got = await federation(request).get(p, GetRequest(refs=[ref], history=True))
    return render(request, "pages_history.html", revisions=[r for i in got.items for r in i.history])


@router.get("/r/{ref}/move")
async def move_form(request: Request, ref: str, project: str, node: str = "") -> Response:
    p = await user(request)
    try:
        res = await federation(request).map(p, MapRequest(root=project, depth=8))
    except Exception as exc:
        return render(request, "pages_error.html", message=problem(exc))
    nodes = [n for s in res.stores for pr in s.projects for n in pr.nodes]
    return render(request, "pages_move.html", ref=ref, current=node, nodes=nodes)


_DONE = {"add": "added", "edit": "saved", "update-node": "saved", "archive": "archived", "unarchive": "unarchived",
         "verify": "verified", "move": "moved", "promote": "promoted", "flag": "flagged", "unflag": "unflagged",
         "bind": "bound", "unbind": "unbound"}


@router.post("/r/{ref}/{action}")
async def act(request: Request, ref: str, action: str) -> Response:
    p = await user(request)
    f = await form(request)
    fed = federation(request)
    try:
        if action in ("flag", "unflag", "bind", "unbind"):
            args = {"ref": ref, **({"remote": f.get("remote", "").strip()} if action.endswith("bind") else {})}
            await fed.admin(p, AdminRequest(op=action, args=args))
            return done(request, _DONE[action])
        if action == "status":
            if f.get("state") not in get_args(State):
                raise WriteError("state must be one of: " + ", ".join(get_args(State)))
            await fed.page(p, PageRequest.model_validate({"op": "set_status", "ref": ref, "state": f["state"]}))
            return done(request, "status")
        if action == "section" or (action == "add" and f.get("type") == "section"):
            await fed.page(p, PageRequest(op="add_section", page=ref, heading=f.get("heading") or f.get("title", ""),
                                          body=f.get("body", "")))
            return done(request, "added", f"/ui/r/{ref}")
        if action == "page":
            made = await fed.page(p, PageRequest(op="create", page=ref, title=f.get("title", ""),
                                                 summary=f.get("summary", ""), content=f.get("content", "")))
            return done(request, "created", f"/ui/r/{made.ref}")
        if action == "purge":
            await fed.admin(p, AdminRequest(op="purge_entry", args={"ref": ref}))
            return done(request, "purged", f"/ui/r/{f['node']}" if f.get("node") else "/ui")
        res = await fed.write(p, _write_request(action, ref, f))
    except Exception as exc:
        message = problem(exc)
        body = exc.body if isinstance(exc, RemoteError) else {}
        dups = exc.duplicates if isinstance(exc, WriteError) else [
            Duplicate.model_validate(d) for d in body.get("duplicates", [])]
        return render(request, "pages_error.html", message=message, code=getattr(exc, "code", body.get("code")),
                      duplicates=dups)
    return done(request, _DONE[action], f"/ui/r/{res.ref}" if action == "add" else None)


def _pattern(text: str, regex: bool) -> re.Pattern[str] | None:
    try:
        return safe_regex(text[:200] if regex else re.escape(text[:200]), re.IGNORECASE) if text else None
    except ValueError:
        return None


@router.get("/search")
async def search_page(request: Request, q: str = "", types: str = "", store: str = "", mode: str = "concepts",
                      regex: str = "", src: str = "", sel: str = "") -> Response:
    p = await user(request)
    fed = federation(request)
    grep, chosen = mode == "grep", [t for t in types.split(",") if t in ENTRY_TYPES]
    ctx: dict[str, Any] = {"q": q, "chosen": chosen, "store": store, "mode": "grep" if grep else "concepts",
                           "regex": regex, "src": src, "hits": [], "nodes": [], "counts": {}, "sources": {}}
    wanted = [] if grep else concepts(q)
    if not (q.strip() if grep else wanted):
        return render(request, "search.html", **ctx)
    unreachable: list[str] = []
    try:
        if grep:
            res = await fed.search(p, SearchRequest(pattern=q[:200], regex=bool(regex),
                                                    stores=[store] if store else None, limit=50))
            found: list[GrepHit | HitOut] = list(res.grep)
            unreachable = res.unreachable
            rx = _pattern(q, bool(regex))
        else:
            res = await fed.search(p, SearchRequest(concepts=wanted, stores=[store] if store else None, limit=50))
            found, unreachable = list(res.hits), res.unreachable
            ctx |= {"nodes": res.nodes, "common_only": res.common_only}
            rx = _pattern("|".join(re.escape(v) for c in wanted for v in c.split("|") if v), True)
    except Exception as exc:
        return render(request, "search.html", error=problem(exc), **ctx)
    counts = Counter(h.type for h in found)
    sources = Counter(h.provenance for h in found if isinstance(h, HitOut) and h.provenance)
    hits = [h for h in found if (not chosen or h.type in chosen) and (not src or getattr(h, "provenance", "") == src)]
    cur = next((h for h in hits if h.ref == sel), hits[0] if hits else None)
    preview = (await items(fed, p, [cur.ref])).get(cur.ref) if cur else None
    rules = {r.ref: r for r in await fed.rules(p)} if any(h.type == "rule" for h in hits) else {}
    pages = {n.ref: (n.inject, n.binds) for n in await all_pages(fed, p)} if hits or ctx["nodes"] else {}
    return render(request, "search.html", **ctx | {"hits": hits, "counts": counts, "sources": sources, "cur": cur,
                                                    "preview": preview, "rx": rx, "mark": mark, "rules": rules,
                                                    "pages": pages, "unreachable": unreachable})
