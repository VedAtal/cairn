from __future__ import annotations

import hmac
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, Response

from .. import __version__
from ..core import accounts, admin
from ..core.access import NotFound, Principal, scope_for
from ..core.inject import actions, assign, key, pages, render
from ..core.store import Download, Federation
from ..core.write import WriteError
from ..files import MAX_FILE
from ..models import (
    AdminRequest,
    AdminResponse,
    Archived,
    BootstrapRequest,
    Change,
    ChangesetOut,
    Draft,
    GetRequest,
    GetResponse,
    Graph,
    InjectRequest,
    InjectResponse,
    MapRequest,
    MapResponse,
    PageRequest,
    Rule,
    SearchRequest,
    SearchResponse,
    SessionOp,
    StampRequest,
    WriteRequest,
    WriteResponse,
)
from .health import API_VERSION

router = APIRouter(prefix="/api/v1")


def federation(request: Request) -> Federation:
    fed: Federation = request.app.state.federation
    return fed


def _principal(request: Request) -> Principal:
    principal: Principal = request.state.principal
    return principal


@router.get("/hello")
async def hello(request: Request, nonce: str = Query("", max_length=64)) -> dict[str, Any]:
    state = request.app.state
    out = {"store": state.settings.alias, "mode": state.settings.mode, "version": __version__,
           "api_version": API_VERSION}
    if nonce and state.local_port is not None:  # proves to clients that this port is ours before they send the token
        out["proof"] = hmac.new(state.local_token.encode(), nonce.encode(), "sha256").hexdigest()
    return out


@router.post("/bootstrap")
async def bootstrap(request: Request, body: BootstrapRequest) -> dict[str, str]:
    async with request.app.state.engine.begin() as conn:
        key, link = await admin.bootstrap(conn, body.token, body.email, body.name)
    return {"api_key": key, "password_link": link, "store": request.app.state.settings.alias}


@router.post("/search")
async def search(request: Request, body: SearchRequest) -> SearchResponse:
    return await federation(request).search(_principal(request), body)


@router.post("/get")
async def get(request: Request, body: GetRequest) -> GetResponse:
    return await federation(request).get(_principal(request), body)


@router.post("/map")
async def map_(request: Request, body: MapRequest) -> MapResponse:
    return await federation(request).map(_principal(request), body)


@router.post("/write")
async def write(request: Request, body: WriteRequest) -> WriteResponse:
    return await federation(request).write(_principal(request), body)


@router.post("/admin")
async def admin_(request: Request, body: AdminRequest) -> AdminResponse:
    return await federation(request).admin(_principal(request), body)


@router.post("/inject")
async def inject(request: Request, body: InjectRequest) -> InjectResponse:
    groups, unreachable = await federation(request).inject(_principal(request), body)
    mine = groups if body.part is None else [
        g for g, k in zip(groups, assign(groups, body.parts), strict=True) if k == body.part]
    if body.only is not None:
        mine = [g for g in mine if key(g) in body.only]
    text = render(mine, body.budget) if body.render else ""
    if body.render and unreachable and not body.part and body.only is None:
        text += f"\n(Cairn store unreachable: {', '.join(unreachable)})"
    # The page digests and the command rules cover every part, so a part's answer still speaks for the session.
    return InjectResponse(text=text, groups=[] if body.render else mine, pages=pages(groups), actions=actions(groups))


@router.post("/page")
async def page(request: Request, body: PageRequest) -> WriteResponse:
    return await federation(request).page(_principal(request), body)


@router.post("/stamp")
async def stamp(request: Request, body: StampRequest) -> dict[str, int]:
    return {"stamped": await federation(request).stamp(_principal(request), body)}


@router.post("/files")
async def upload(request: Request, page: str, name: str, mime: str | None = None) -> WriteResponse:
    if int(request.headers.get("content-length") or 0) > MAX_FILE:
        raise WriteError(f"files over {MAX_FILE // 1024 // 1024} MB aren't attached; attach a link instead")
    data = await request.body()
    if not data or len(data) > MAX_FILE:
        raise WriteError(f"send the file's bytes as the body, at most {MAX_FILE // 1024 // 1024} MB")
    return await federation(request).upload(_principal(request), page, name, data, mime)


@router.get("/files/{ref}")
async def file(request: Request, ref: str) -> Response:
    found = await federation(request).file(_principal(request), ref)
    if found is None:
        raise NotFound(f"{ref} has no stored file you can read")
    return attachment(found)


def attachment(found: Download) -> Response:
    # Never rendered: an attached page could run script with this origin's session.
    return Response(found.data, media_type=found.mime or "application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename*=utf-8''{quote(found.name)}", "X-Cairn-Name": quote(found.name),
        "Content-Security-Policy": "default-src 'none'; sandbox", "X-Content-Type-Options": "nosniff"})


@router.get("/drafts")
async def drafts(request: Request, session: str | None = None, agent: str | None = None) -> list[Draft]:
    return await federation(request).drafts(_principal(request), session, agent)


@router.get("/rules")
async def rules(request: Request) -> list[Rule]:
    return await federation(request).rules(_principal(request))


@router.get("/changesets")
async def changesets(request: Request, store: str | None = None,
                     limit: int = Query(30, ge=1, le=100)) -> list[ChangesetOut]:
    return await federation(request).changesets(_principal(request), store, limit)


@router.post("/changesets/{op}")
async def changeset_op(request: Request, op: Literal["review", "revert"], body: SessionOp) -> dict[str, Any]:
    return await federation(request).session_op(_principal(request), op, body)


@router.get("/changes")
async def changes(request: Request, store: str | None = None, before: int | None = None,
                  limit: int = Query(50, ge=1, le=200)) -> list[Change]:
    return await federation(request).changes(_principal(request), store, before, limit)


@router.get("/archived")
async def archived(request: Request, store: str | None = None) -> list[Archived]:
    return await federation(request).archived(_principal(request), store)


@router.get("/graph")
async def graph(request: Request, project: str) -> Graph:
    return await federation(request).graph(_principal(request), project)


@router.post("/ui/ticket")
async def ui_ticket(request: Request) -> dict[str, str]:
    async with request.app.state.engine.begin() as conn:
        return {"ticket": await accounts.ui_ticket(conn, _principal(request))}


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    state = request.app.state
    remote = state.settings.remote()
    async with state.engine.connect() as conn:
        counts = await admin.counts(conn, sorted((await scope_for(conn, _principal(request))).readable))
    return {"store": state.settings.alias, "mode": state.settings.mode, "version": __version__, "counts": counts,
            "remote": remote.url if remote else None,
            "git": state.git.status() if state.git else {"enabled": False}}


@router.post("/git/push")
async def git_push(request: Request) -> dict[str, Any]:
    _principal(request)
    if not request.app.state.git:
        raise WriteError("git mode is off; turn it on with cairn git enable")
    return await request.app.state.git.push_now()  # type: ignore[no-any-return]


@router.post("/git/purge")
async def git_purge(request: Request) -> dict[str, Any]:
    _principal(request)
    if not request.app.state.git:
        raise WriteError("git mode is off")
    return await request.app.state.git.purge_history()  # type: ignore[no-any-return]
