from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..core.access import NotFound, Principal
from ..core.admin import AUDIT_PAGE
from ..core.store import RemoteError
from ..core.write import WriteError, slugify
from ..models import AdminRequest, Archived, Change, WriteRequest
from ..routers.api import federation
from .base import form, problem, render, user
from .review import day

router = APIRouter(prefix="/ui")
PAGE = 50
VIEWS = {"teams": "Teams", "people": "People", "account": "Your account", "audit": "Audit log"}
Call = Callable[..., Awaitable[dict[str, Any]]]


class Names:
    """What people call things that the API names by email, slug and ref."""

    def __init__(self, users: list[dict[str, Any]], teams: list[dict[str, Any]]) -> None:
        self.people = {u["email"]: u["name"] for u in users}
        self.teams = {t["slug"]: t["name"] for t in teams}
        self.projects = {pr["ref"]: pr["name"] for t in teams for pr in t["projects"]}

    def said(self, op: str, d: dict[str, Any]) -> str:
        """An admin op as a sentence, for the notice after it and for the audit log."""
        person = self.people.get(d.get("email", ""), d.get("email"))
        slug, ref, role = d.get("team") or d.get("slug", ""), d.get("project", ""), d.get("role")
        team, project = self.teams.get(slug, slug), self.projects.get(ref, ref)
        return {
            "create_key": f"Created the key {d.get('name') or '(no name)'}",
            "revoke_key": f"Revoked the key {d.get('name') or d.get('prefix')}",
            "connect": f"Connected {d.get('app') or 'an app'}",
            "disconnect": f"Disconnected {d.get('app') or 'an app'}",
            "create_user": f"Created an account for {person}",
            "password_link": f"Made a set-password link for {person}",
            "set_user_active": f"{'Reactivated' if d.get('active') else 'Deactivated'} {person}",
            "create_team": f"Created the team {d.get('name') or slug}",
            "archive_team": f"Archived the team {team}",
            "unarchive_team": f"Restored the team {team}",
            "add_person": f"Added {person} to {team}",
            "set_team_member": f"Made {person} {'an admin' if role == 'admin' else 'a member'} of {team}" if role
                               else f"Removed {person} from {team}",
            "create_project": f"Created the project {d.get('name') or slug} in {self.teams.get(d.get('team', ''), '')}",
            "archive_project": f"Archived the project {project}",
            "unarchive_project": f"Restored the project {project}",
            "set_project_member": f"Gave {person} {role} access to {project}" if role
                                  else f"Took away {person}'s access to {project}",
            "flag": f"Sent {d.get('ref')} to every session",
            "unflag": f"Stopped sending {d.get('ref')} to every session",
            "bind": f"Bound {d.get('ref')} to {d.get('remote')}",
            "unbind": f"Unbound {d.get('ref')} from {d.get('remote')}",
            "move": f"Moved {d.get('ref')} to {d.get('node') or project}",
            "purge_entry": f"Permanently deleted {d.get('ref')}",
        }.get(op) or f"{op} {', '.join(f'{k} {v}' for k, v in d.items())}"


@router.get("/projects/new")
async def new_project(request: Request, team: str = "") -> Response:
    return await _new_project(request, await user(request), {"team": team}, None)


@router.post("/projects/new")
async def create_project(request: Request) -> Response:
    p = await user(request)
    f = await form(request)
    slug = slugify(f.get("name", ""))
    store, _, team = f.get("team", "").rpartition("/")
    try:
        made = await federation(request).admin(p, AdminRequest(op="create_project", store=store or None, args={
            "team": team, "slug": slug, "name": f.get("name", "").strip()}))
    except Exception as exc:
        return await _new_project(request, p, f, problem(exc))
    return RedirectResponse(f"/ui/r/{made.result['project']}?done=created", status_code=303)


async def _new_project(request: Request, p: Principal, f: dict[str, str], error: str | None) -> Response:
    teams: list[tuple[str, dict[str, Any]]] = []
    for s in federation(request).stores:
        try:
            found = (await federation(request).admin(p, AdminRequest(op="teams", store=s.alias))).result["teams"]
        except Exception as exc:
            error = error or problem(exc)
            continue
        teams += [(s.alias, t) for t in found if t["admin"] and not t["archived"]]
    return render(request, "project_new.html", teams=teams, f=f, error=error)


def _store(request: Request, store: str | None) -> str:
    return store or federation(request).stores[0].alias


@router.get("/changes")
async def changes(request: Request, store: str | None = None, before: int | None = None) -> HTMLResponse:
    p = await user(request)
    store, rows, error = _store(request, store), list[Change](), None
    try:
        rows = await federation(request).changes(p, store, before, PAGE)
    except Exception as exc:
        error = problem(exc)
    older = rows[-1].seq if len(rows) == PAGE else None
    return render(request, "changes.html", store=store, rows=rows, before=before, older=older, error=error)


@router.get("/archived")
async def archived(request: Request, store: str | None = None) -> HTMLResponse:
    return await _archived(request, await user(request), store, None)


@router.post("/archived")
async def unarchive(request: Request, store: str | None = None) -> HTMLResponse:
    p = await user(request)
    ref = (await form(request)).get("ref", "")
    try:
        await federation(request).write(p, WriteRequest(op="unarchive", ref=ref))
        notice: dict[str, Any] = {"text": f"Restored {ref}"}
    except Exception as exc:
        notice = {"at": ref, "error": problem(exc)}
    return await _archived(request, p, store, notice)


async def _archived(request: Request, p: Principal, store: str | None, notice: dict[str, Any] | None) -> HTMLResponse:
    store, rows, error = _store(request, store), list[Archived](), None
    try:
        rows = await federation(request).archived(p, store)
    except Exception as exc:
        error = problem(exc)
    if notice and notice.get("at") not in {a.ref for a in rows}:
        notice.pop("at", None)
    return render(request, "archived.html", store=store, rows=rows, error=error, notice=notice)


@router.get("/admin")
async def admin_page(request: Request, store: str | None = None, view: str = "",
                     before: int | None = None) -> HTMLResponse:
    return await _admin(request, await user(request), _store(request, store), view, None, before)


@router.post("/admin")
async def admin_action(request: Request, store: str | None = None, view: str = "") -> HTMLResponse:
    p = await user(request)
    store = _store(request, store)
    # A field left empty is one not given, so an access of "" takes it away.
    f = {k: v.strip() for k, v in (await form(request)).items() if k != "csrf" and v.strip()}
    if "email" in f:
        f["email"] = f["email"].lower()  # as accounts keep it
    op = f.pop("op", "")
    call = _caller(request, p, store)
    try:
        if op == "add_person":
            result = await _add_person(call, f)
        else:
            result = await call(op, **_args(op, f))
        notice: dict[str, Any] = {"op": op, "args": _args(op, f), "secrets": _secrets(request, store, result)}
    except Exception as exc:
        notice = {"error": problem(exc)}
    return await _admin(request, p, store, view, notice, None)


def _caller(request: Request, p: Principal, store: str) -> Call:
    async def call(op: str, **args: Any) -> dict[str, Any]:
        return (await federation(request).admin(p, AdminRequest(op=op, store=store, args=args))).result

    return call


def _args(op: str, f: dict[str, str]) -> dict[str, Any]:
    args: dict[str, Any] = dict(f)
    if op == "create_key" and (limit := args.pop("limit", "")):
        args[limit] = True
    if op == "create_team":
        args["slug"] = slugify(args.get("name", ""))
    if "active" in args:
        args["active"] = args["active"] == "true"
    return args


async def _add_person(call: Call, f: dict[str, str]) -> dict[str, Any]:
    team, email, role = f.get("team", ""), f.get("email", ""), f.get("role", "member")
    if email in (await call("members", team=team))["members"]:
        raise WriteError(f"{email} is already in this team. Change their access in the table.")
    made: dict[str, Any] = {}
    if (await call("whoami"))["instance_admin"] and email not in {u["email"] for u in (await call("users"))["users"]}:
        made = await call("create_user", email=email, name=f.get("name", ""))
    try:
        await call("set_team_member", team=team, email=email, role=role)
    except NotFound:
        raise WriteError(f"{email} has no account here yet. Ask whoever runs this server to add them.") from None
    if role == "member":  # a team's admins write everywhere in it
        for key, access in f.items():
            if key.startswith("access:"):
                await call("set_project_member", project=key.removeprefix("access:"), email=email, role=access)
    return made


def _secrets(request: Request, store: str, result: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    if link := result.get("password_link"):
        remote = request.app.state.settings.remote()
        base = remote.url if remote and remote.alias == store else str(request.base_url)
        out.append(("Send them this link to set their password. It works once, within 7 days.",
                    base.rstrip("/") + link))
    if key := result.get("api_key"):
        out.append(("Their API key, only needed for the Cairn CLI. It won't be shown again." if link else
                    "Copy the key now. It won't be shown again.", str(key)))
    return out


async def _admin(request: Request, p: Principal, store: str, view: str, notice: dict[str, Any] | None,
                 before: int | None) -> HTMLResponse:
    call = _caller(request, p, store)
    try:
        who, listing = await call("whoami"), (await call("teams"))["teams"]
        users = (await call("users"))["users"] if who["instance_admin"] else []
        names = Names(users, listing)
        alone = request.app.state.settings.mode == "local" and store == "me"
        views = [v for v in VIEWS if who["instance_admin"] or v in ("teams", "account")]
        if alone:
            views.remove("people")
        if view not in views:
            view = "teams" if any(t["admin"] for t in listing) else "account"
        shown: dict[str, Call] = {"teams": _teams, "people": _people, "account": _account, "audit": _audit}
        ctx = await shown[view](request, call, names, listing=listing, users=users, before=before)
    except Exception as exc:
        return render(request, "admin.html", store=store, error=problem(exc), notice=notice, views=[], view="")
    if notice and "op" in notice:
        notice["text"] = names.said(notice["op"], notice["args"])
    return render(request, "admin.html", store=store, notice=notice, who=who, names=names, alone=alone,
                  views=[(v, VIEWS[v]) for v in views], view=view, title=VIEWS[view], day=day, **ctx)


async def _members(call: Call, **where: str) -> dict[str, str]:
    try:
        found: dict[str, str] = (await call("members", **where))["members"]
        return found
    except (NotFound, RemoteError):  # someone with no project in a team can't see who else is in it
        return {}


async def _teams(_: Request, call: Call, names: Names, listing: list[dict[str, Any]], **__: Any) -> dict[str, Any]:
    teams = []
    for t in listing:
        if t["archived"]:
            continue
        live = [pr for pr in t["projects"] if not pr["archived"]]
        members = await _members(call, team=t["slug"])
        people = sorted(members, key=lambda e: (members[e] != "admin", str(names.people.get(e, e)).lower()))
        access = {pr["ref"]: await _members(call, project=pr["ref"]) for pr in live}
        teams.append({**t, "projects": live, "shelved": [pr for pr in t["projects"] if pr["archived"]],
                      "people": [(e, members[e]) for e in people], "access": access,
                      "idle": [e for e in people if members[e] == "member"
                               and not any(e in a for a in access.values())]})
    return {"teams": teams, "shelved": [t for t in listing if t["archived"]]}


async def _people(_: Request, call: Call, names: Names, listing: list[dict[str, Any]], users: list[dict[str, Any]],
                  **__: Any) -> dict[str, Any]:
    teams = [(t["name"], await _members(call, team=t["slug"])) for t in listing if not t["archived"]]
    people = sorted(users, key=lambda u: (not u["active"], u["name"].lower()))
    return {"people": [{**u, "teams": [(name, m[u["email"]]) for name, m in teams if u["email"] in m]}
                       for u in people]}


async def _account(request: Request, call: Call, names: Names, **_: Any) -> dict[str, Any]:
    try:
        connections = (await call("connections"))["connections"]
    except RemoteError:  # a remote from before apps could connect
        connections = []
    keys = (await call("keys"))["keys"]
    oauth = request.app.state.oauth
    return {"connections": connections, "keys": [k for k in keys if not k["revoked_at"]],
            "revoked": [k for k in keys if k["revoked_at"]], "connect_url": oauth.resource if oauth else None}


async def _audit(_: Request, call: Call, names: Names, before: int | None, **__: Any) -> dict[str, Any]:
    rows = (await call("audit", **({"before": before} if before else {})))["audit"]
    return {"rows": [{"at": r["at"], "who": names.people.get(r["by"], r["by"]),
                      "what": names.said(r["op"], r["detail"])} for r in rows],
            "before": before, "older": rows[-1]["id"] if len(rows) == AUDIT_PAGE else None}
