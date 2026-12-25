from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from mcp.server.auth.provider import construct_redirect_uri
from mcp.shared.auth import InvalidRedirectUriError
from pydantic import AnyUrl, ValidationError

from ..app.oauth import LOOPBACK, Client, OAuth
from ..core.access import NotFound
from ..models import AdminRequest
from ..routers.api import federation
from .base import form, render, user

router = APIRouter(prefix="/ui")


async def _asked(request: Request) -> tuple[Client, AnyUrl] | None:
    """The app and where to send the user back, checked as /authorize did: this URL can be opened without it."""
    oauth: OAuth | None = request.app.state.oauth
    if oauth is None:
        raise NotFound()
    q = request.query_params
    client = await oauth.get_client(q.get("client_id", ""))
    if client is None or not q.get("code_challenge"):
        return None
    try:
        return client, client.validate_redirect_uri(AnyUrl(q["redirect_uri"]) if "redirect_uri" in q else None)
    except (InvalidRedirectUriError, ValidationError):
        return None


@router.get("/connect")
async def connect_page(request: Request) -> Response:
    p = await user(request)
    if (asked := await _asked(request)) is None:
        return render(request, "connect.html", 400)
    client, back = asked
    who = (await federation(request).admin(p, AdminRequest(op="whoami"))).result
    return render(request, "connect.html", app=(client.client_name or "An app")[:80], who=who["email"],
                  host="an app on this device" if back.host in LOOPBACK else back.host)


@router.post("/connect")
async def connect(request: Request) -> Response:
    p = await user(request)
    if (asked := await _asked(request)) is None:
        return render(request, "connect.html", 400)
    client, back = asked
    q = request.query_params
    if (await form(request)).get("answer") == "connect":
        answer = {"code": await request.app.state.oauth.approve(p.user_id, client, q["code_challenge"],
                                                                q.get("redirect_uri"))}
    else:
        answer = {"error": "access_denied"}
    return RedirectResponse(construct_redirect_uri(str(back), **answer, state=q.get("state")), status_code=303)
