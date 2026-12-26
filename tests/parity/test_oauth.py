from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx2
import pytest
from mcp.client.auth import OAuthClientProvider
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from sqlalchemy import delete, select, update

from cairn.app import oauth
from cairn.core import maintenance
from cairn.core.write import now
from cairn.db.schema import credentials, oauth_clients
from tests.conftest import UI, hosted_app, sqlite_url

URL = "http://localhost:8000"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
PASSWORD = "root password!"


@pytest.fixture(params=["sqlite", "postgres"])
async def ui(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[UI]:
    url = sqlite_url(tmp_path) if request.param == "sqlite" else request.getfixturevalue("fresh_pg_url")
    async with hosted_app(url, "http://LocalHost:8000/") as app:
        await app.client.post("/ui/set-password", data={
            "token": app.app.state.password_link.split("token=")[1], "password": PASSWORD, "confirm": PASSWORD})
        yield app


class App:
    """An MCP client using the SDK's own OAuth flow; the user's browser is `ui.client`."""

    def __init__(self, ui: UI) -> None:
        self.ui, self.page, self.back = ui, "", ""
        self.tokens: OAuthToken | None = None
        self.info: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.info = client_info

    async def browse(self, url: str) -> None:
        browser = self.ui.client
        page = await browser.get(url, follow_redirects=True)
        if page.url.path == "/ui/login":
            page = await browser.post("/ui/login", follow_redirects=True, data={
                "email": "root@acme.dev", "password": PASSWORD, "next": page.url.params["next"]})
        self.page = page.text
        self.back = (await browser.post(str(page.url), headers=self.ui.csrf(), data={"answer": "connect"})
                     ).headers["location"]

    async def returned(self) -> AuthorizationCodeResult:
        assert self.back.startswith(f"{CALLBACK}?")
        return AuthorizationCodeResult(**dict(parse_qsl(urlsplit(self.back).query)))

    @asynccontextmanager
    async def session(self) -> AsyncIterator[ClientSession]:
        metadata = OAuthClientMetadata.model_validate({
            "client_name": "Claude", "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"})
        auth = OAuthClientProvider(f"{URL}/mcp", metadata, self, self.browse, self.returned)
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.ui.app), auth=auth) as http, \
                streamable_http_client(f"{URL}/mcp", http_client=http) as streams, \
                ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            yield session

    async def call(self, tool: str, **args: Any) -> str:
        async with self.session() as s:
            return str((await s.call_tool(tool, args)).content[0].text)  # type: ignore[union-attr]

    async def refresh(self, token: str) -> int:
        assert self.info
        resp = await self.ui.client.post("/token", data={
            "grant_type": "refresh_token", "refresh_token": token, "client_id": self.info.client_id})
        if resp.status_code == 200:
            self.tokens = OAuthToken.model_validate(resp.json())
        else:
            assert resp.json()["error"] == "invalid_grant"
        return int(resp.status_code)

    async def status(self) -> int:
        assert self.tokens
        return int((await self.ui.client.post("/api/v1/map", json={}, headers={
            "Authorization": f"Bearer {self.tokens.access_token}"})).status_code)


async def test_an_app_signs_in_as_its_user_until_disconnected(ui: UI) -> None:
    app = App(ui)
    assert '"email": "root@acme.dev"' in await app.call("admin", op="whoami")
    assert "Connect Claude?" in app.page and "claude.ai" in app.page and "root@acme.dev" in app.page
    assert (await app.call("admin", op="create_team", args={"slug": "eng"})).startswith("error (admin_required)")
    assert await app.call("standing_instructions") == "None are flagged."

    listed = (await ui.client.get("/ui/admin?view=account")).text
    client = re.search(r'name="client" value="([^"]+)"', listed)
    assert client
    await ui.client.post("/ui/admin", headers=ui.csrf(), data={"op": "disconnect", "client": client[1]})
    assert app.tokens and app.tokens.refresh_token
    assert await app.status() == 401 and await app.refresh(app.tokens.refresh_token) == 400


async def test_a_replaced_refresh_token_works_briefly_then_ends_the_connection(ui: UI) -> None:
    app = App(ui)
    await app.call("map")
    assert app.tokens and app.tokens.refresh_token
    first = app.tokens.refresh_token
    assert [await app.refresh(first), await app.refresh(first), await app.status()] == [200, 200, 200]
    async with ui.app.state.engine.begin() as conn:
        await conn.execute(update(credentials).where(credentials.c.revoked_at.is_not(None))
                           .values(revoked_at=now() - timedelta(minutes=2)))
    assert await app.refresh(first) == 400
    assert await app.status() == 401 and await app.refresh(app.tokens.refresh_token) == 400


async def test_a_new_password_ends_every_connection(ui: UI) -> None:
    app = App(ui)
    await app.call("map")
    link = (await ui.client.post("/api/v1/admin", headers={"Authorization": f"Bearer {ui.api_token}"}, json={
        "op": "password_link", "args": {"email": "root@acme.dev"}})).json()["result"]["password_link"]
    await ui.client.post("/ui/set-password", data={
        "token": link.split("token=")[1], "password": "another password", "confirm": "another password"})
    assert app.tokens and app.tokens.refresh_token
    assert await app.status() == 401 and await app.refresh(app.tokens.refresh_token) == 400


async def test_tokens_stop_when_they_expire_or_their_user_is_deactivated(ui: UI) -> None:
    app = App(ui)
    await app.call("map")
    assert app.tokens and app.tokens.refresh_token
    async with ui.app.state.engine.begin() as conn:
        await conn.execute(update(credentials).where(credentials.c.kind == "oauth_access").values(expires_at=now()))
    assert await app.status() == 401
    assert await app.refresh(app.tokens.refresh_token) == 200 and await app.status() == 200
    await ui.client.post("/api/v1/admin", headers={"Authorization": f"Bearer {ui.api_token}"}, json={
        "op": "set_user_active", "args": {"email": "root@acme.dev", "active": False}})
    assert await app.status() == 401 and await app.refresh(app.tokens.refresh_token) == 400


async def register(ui: UI, **metadata: Any) -> Any:
    return await ui.client.post("/register", json={"client_name": "X", "redirect_uris": [CALLBACK],
                                                   "token_endpoint_auth_method": "none"} | metadata)


async def test_approval_sends_a_code_only_where_the_app_registered(ui: UI) -> None:
    await ui.login()
    client = (await register(ui, redirect_uris=[CALLBACK, "http://localhost:1/callback"])).json()["client_id"]

    async def ask(back: str, answer: str = "connect", csrf: bool = True, **extra: str) -> Any:
        url = httpx2.URL("/ui/connect", params={"client_id": client, "code_challenge": "c", "state": "s",
                                                "redirect_uri": back, **extra})
        return await ui.client.post(str(url), headers=ui.csrf() if csrf else {}, data={"answer": answer})

    def query(resp: Any) -> dict[str, list[str]]:
        return parse_qs(urlsplit(resp.headers["location"]).query)

    assert set(query(await ask(CALLBACK))) == {"code", "state"}
    assert (await ask("http://localhost:3118/callback")).headers["location"].startswith("http://localhost:3118/")
    assert query(await ask(CALLBACK, "cancel")) == {"error": ["access_denied"], "state": ["s"]}
    assert (await ask("https://evil.example/")).status_code == 400
    assert (await ask("https://claude.ai:3118/api/mcp/auth_callback")).status_code == 400
    assert (await ask(CALLBACK, client_id="nope")).status_code == 400
    assert (await ask(CALLBACK, csrf=False)).headers["location"] == "/ui"


async def test_registration_is_bounded_and_unapproved_apps_are_forgotten(
        ui: UI, monkeypatch: pytest.MonkeyPatch) -> None:
    app = App(ui)
    await app.call("map")
    monkeypatch.setattr(oauth, "MAX_UNAPPROVED", 1)
    assert (await register(ui, client_name="x" * 9000)).status_code == 400
    for lookalike in ("web+claude://claude.ai/cb", "evil://localhost/cb", "http://claude.ai/cb"):
        assert (await register(ui, redirect_uris=[CALLBACK, lookalike])).json()["error"] == "invalid_redirect_uri"
    assert [(await register(ui)).status_code for _ in range(2)] == [201, 400]
    async with ui.app.state.engine.begin() as conn:
        await conn.execute(update(oauth_clients).values(created_at=now() - timedelta(days=2)))
        await conn.execute(delete(credentials).where(credentials.c.client_id.is_not(None)))  # as disconnecting does
        await maintenance.prune(conn)
        assert app.info and (await conn.execute(select(oauth_clients.c.id))).scalars().all() == [app.info.client_id]


async def test_without_a_public_url_there_is_no_sign_in(hosted_ui: UI) -> None:
    refused = await hosted_ui.client.post("/mcp", json={})
    assert (refused.status_code, refused.headers["www-authenticate"]) == (401, "Bearer")
    paths = ("/.well-known/oauth-authorization-server", "/authorize", "/ui/connect")
    await hosted_ui.login()
    assert [(await hosted_ui.client.get(p)).status_code for p in paths] == [404, 404, 404]
