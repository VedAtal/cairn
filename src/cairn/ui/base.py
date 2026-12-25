from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from ..core import accounts
from ..core.access import AccessError, NotFound, Principal
from ..core.refs import RefError
from ..core.store import Federation, RemoteError, StoreUnavailable
from ..core.write import WriteError
from ..models import GetRequest, Item, MapNode, MapRequest
from .prose import REF, highlight, markdown

HERE = Path(__file__).parent
# Content hash in asset paths, modules' imports included, so an upgrade never leaves a browser on stale files.
ASSETS = hashlib.sha256(b"".join(p.read_bytes() for p in sorted((HERE / "static").iterdir()))).hexdigest()[:12]
templates = Jinja2Templates(directory=HERE / "templates")
router = APIRouter(prefix="/ui")
OPS = {"add": "Added", "update": "Updated", "archive": "Archived", "unarchive": "Unarchived", "verify": "Verified",
       "promote": "Promoted", "move": "Moved", "create_node": "Created page", "update_node": "Updated page",
       "expire": "Expired", "flag": "Flagged", "unflag": "Unflagged", "bind": "Bound", "unbind": "Unbound"}
_PV = {"reviewed": ("r", "Reviewed"), "unreviewed": ("n", "Unreviewed"), "draft": ("n", "Draft")}


# What a finished action says; a key in the redirect picks one, so a link can't put words on the page.
FLASH = {"verified": "Marked still true today.", "saved": "Saved.", "added": "Added.", "created": "Created.",
         "archived": "Archived: it's out of search and sessions until you unarchive it.", "unarchived": "Unarchived.",
         "moved": "Moved.", "flagged": "Every session now gets this.", "unflagged": "Sessions no longer all get this.",
         "bound": "Bound: sessions in that repo now get this page's briefing.", "unbound": "Unbound from that repo.",
         "status": "Status updated.", "promoted": "Promoted: it is out of drafts, so search and sessions see it.",
         "purged": "Purged for good."}


class LoginRequired(Exception):
    pass


class StalePage(Exception):
    pass


def linkrefs(text: str) -> Markup:
    html = REF.sub(lambda m: f'<a href="/ui/r/{m.group(1)}">{m.group(1)}</a>', str(escape(text)))
    return Markup(html.replace("\n", "<br>"))


def age(day: str | None) -> int:
    try:
        # Stored dates are UTC: compare with UTC's today, so a check made this evening isn't a day in the future.
        return max(0, (datetime.now(UTC).date() - date.fromisoformat(str(day)[:10])).days)
    except ValueError:
        return 0


templates.env.filters |= {"linkrefs": linkrefs, "markdown": markdown, "highlight": highlight, "age": age}


def cookie_name(request: Request) -> str:
    port = request.app.state.local_port
    return f"cairn_session_{port}" if port else "cairn_session"  # cookies ignore ports; keep local servers apart


def _csrf(session: str) -> str:
    return hmac.new(session.encode(), b"csrf", hashlib.sha256).hexdigest()[:32]


async def user(request: Request) -> Principal:
    """Raises LoginRequired; non-GET requests must carry the session's CSRF token."""
    session = request.cookies.get(cookie_name(request))
    if not session:
        raise LoginRequired()
    async with request.app.state.engine.connect() as conn:
        principal = await accounts.session_principal(conn, session)
    if principal is None:
        raise LoginRequired()
    if request.method != "GET":
        given = request.headers.get("x-csrf") or (await form(request)).get("csrf", "")
        if not hmac.compare_digest(given, _csrf(session)):
            raise StalePage()
    request.state.principal, request.state.csrf = principal, _csrf(session)
    return principal


async def form(request: Request) -> dict[str, str]:
    if "form" not in request.state._state:
        raw = parse_qs((await request.body()).decode(), keep_blank_values=True)
        request.state.form = {k: v[-1] for k, v in raw.items()}
    return dict(request.state.form)


def walk(nodes: list[MapNode]) -> Iterator[MapNode]:
    for n in nodes:
        yield n
        yield from walk(n.children)


async def all_pages(fed: Federation, p: Principal) -> list[MapNode]:
    found = await fed.map(p, MapRequest(depth=8))
    return [n for s in found.stores for pr in s.projects for n in walk(pr.nodes)]


async def items(fed: Federation, p: Principal, refs: list[str]) -> dict[str, Item]:
    refs, out = list(dict.fromkeys(refs)), dict[str, Item]()
    for i in range(0, len(refs), 20):
        out |= {it.ref: it for it in (await fed.get(p, GetRequest(refs=refs[i:i + 20]))).items if it.status == "ok"}
    return out


def mark(provenance: str | None) -> tuple[str, str]:
    return _PV.get(provenance or "", ("", ""))


def render(request: Request, template: str, status: int = 200, **ctx: Any) -> HTMLResponse:
    state = request.app.state
    ctx |= {"assets": f"/ui/static/{ASSETS}", "local": state.settings.mode == "local", "path": request.url.path,
            "stores": [s.alias for s in state.federation.stores], "csrf": getattr(request.state, "csrf", ""),
            "flash": FLASH.get(request.query_params.get("done", ""))}
    if principal := getattr(request.state, "principal", None):
        ctx |= {"me": principal}
    return templates.TemplateResponse(request, template, ctx, status_code=status, headers={"X-Frame-Options": "DENY"})


def problem(exc: Exception) -> str:
    if isinstance(exc, WriteError | AccessError):
        return str(exc)
    if isinstance(exc, NotFound):
        return "not found (or not visible to you)"
    if isinstance(exc, RefError):
        return str(exc)
    if isinstance(exc, RemoteError):
        return str(exc.body.get("message", exc))
    if isinstance(exc, StoreUnavailable):
        return f"store {exc} is unreachable"
    raise exc


def _session_response(request: Request, session: str, to: str) -> Response:
    response = RedirectResponse(to if to.startswith("/ui") else "/ui", status_code=303)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(cookie_name(request), session, max_age=int(accounts.SESSION_TTL.total_seconds()),
                        httponly=True, samesite="lax", secure=secure, path="/")
    return response


@router.get("/login")
async def login_page(request: Request, ticket: str | None = None, next: str = "/ui") -> Response:
    if ticket:
        async with request.app.state.engine.begin() as conn:
            session = await accounts.redeem_ticket(conn, ticket)
        if session:
            return _session_response(request, session, next)
        return render(request, "login.html", 400, error="That login link is invalid or expired.", next=next)
    return render(request, "login.html", next=next)


@router.post("/login")
async def login_submit(request: Request) -> Response:
    fields = await form(request)
    try:
        async with request.app.state.engine.begin() as conn:
            session = await accounts.login(conn, fields.get("email", ""), fields.get("password", ""))
    except AccessError as exc:
        return render(request, "login.html", 429, error=str(exc), next=fields.get("next", "/ui"))
    if not session:
        return render(request, "login.html", 401, error="Wrong email or password.", next=fields.get("next", "/ui"))
    return _session_response(request, session, fields.get("next", "/ui"))


@router.post("/logout")
async def logout(request: Request) -> Response:
    await user(request)
    async with request.app.state.engine.begin() as conn:
        await accounts.logout(conn, request.cookies[cookie_name(request)])
    response = RedirectResponse("/ui/login", status_code=303)
    response.delete_cookie(cookie_name(request), path="/")
    return response


@router.get("/set-password")
async def set_password_page(request: Request, token: str = "") -> Response:
    return render(request, "set_password.html", token=token)


@router.post("/set-password")
async def set_password_submit(request: Request) -> Response:
    fields = await form(request)
    if fields.get("password") != fields.get("confirm"):
        return render(request, "set_password.html", 400, token=fields.get("token", ""), error="Passwords don't match.")
    try:
        async with request.app.state.engine.begin() as conn:
            await accounts.set_password(conn, fields.get("token", ""), fields.get("password", ""))
    except (WriteError, AccessError) as exc:
        return render(request, "set_password.html", 400, token=fields.get("token", ""), error=str(exc))
    return RedirectResponse("/ui/login?next=/ui", status_code=303)


def done(request: Request, key: str, to: str | None = None) -> Response:
    here = urlsplit(request.headers.get("hx-current-url", ""))
    path = to or (here.path if here.path.startswith("/ui") else "/ui")
    kept = [(k, v[-1]) for k, v in parse_qs(here.query).items() if k != "done"] if not to else []
    return Response(status_code=204, headers={"HX-Redirect": f"{path}?{urlencode([*kept, ('done', key)])}"})


def stale_page(request: Request) -> Response:
    if request.headers.get("hx-request"):  # htmx doesn't swap error responses, so reload the page instead
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    back = urlsplit(request.headers.get("referer", ""))
    same_site = back.netloc == request.headers.get("host") and back.path.startswith("/ui")
    return RedirectResponse(back.path + (f"?{back.query}" if back.query else "") if same_site else "/ui",
                            status_code=303)


def login_redirect(request: Request) -> Response:
    if request.headers.get("hx-request"):  # an htmx swap can't follow a redirect to a full page; ask it to
        return Response(status_code=204, headers={"HX-Redirect": "/ui/login"})
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/ui/login?next={quote(target)}", status_code=303)
