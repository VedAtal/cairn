"""Sign-in for MCP clients that can't be given an API key: the MCP SDK serves the protocol, this keeps its state."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.server.auth.routes import (
    build_metadata,
    cors_middleware,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl, ConfigDict, TypeAdapter
from sqlalchemy import Row, func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from starlette.routing import Route

from ..core import accounts
from ..core.write import now
from ..db.schema import audit_log, credentials, oauth_clients, users

CODE_TTL, ACCESS_TTL, REFRESH_TTL = timedelta(minutes=5), timedelta(hours=1), timedelta(days=90)
REPLACED_TTL = timedelta(minutes=1)
MAX_UNAPPROVED, MAX_INFO = 1000, 8192
LOOPBACK = ("localhost", "127.0.0.1", "[::1]")
_URL: TypeAdapter[AnyHttpUrl] = TypeAdapter(AnyHttpUrl, config=ConfigDict(url_preserve_empty_path=True))


class Client(OAuthClientInformationFull):
    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        # An app on the user's machine listens on whichever port is free (RFC 8252 §7.3).
        if redirect_uri and redirect_uri.host in LOOPBACK and _portless(redirect_uri) in map(
                _portless, self.redirect_uris or []):
            return redirect_uri
        return super().validate_redirect_uri(redirect_uri)


def _portless(url: AnyUrl) -> tuple[str | None, ...]:
    return url.scheme, url.host, url.path, url.query


class OAuth(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, engine: AsyncEngine, url: str) -> None:
        url = str(_URL.validate_python(url)).rstrip("/")  # as clients will send it back: lowercase, no default port
        self.engine, self.url, self.resource = engine, url, f"{url}/mcp"
        self.challenge = f'Bearer resource_metadata="{url}/.well-known/oauth-protected-resource/mcp"'

    def routes(self) -> list[Route]:
        issuer, registration = _URL.validate_python(self.url), ClientRegistrationOptions(enabled=True)
        metadata = build_metadata(issuer, None, registration, RevocationOptions())
        # The SDK accepts apps without a secret but doesn't say so.
        metadata.token_endpoint_auth_methods_supported = [
            "none", *(metadata.token_endpoint_auth_methods_supported or [])]
        served = Route("/.well-known/oauth-authorization-server", methods=["GET", "OPTIONS"],
                       endpoint=cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]))
        return [served, *create_auth_routes(self, issuer, client_registration_options=registration),
                *create_protected_resource_routes(_URL.validate_python(self.resource), [issuer], resource_name="Cairn")]

    async def get_client(self, client_id: str) -> Client | None:
        async with self.engine.connect() as conn:
            info = (await conn.execute(select(oauth_clients.c.info).where(
                oauth_clients.c.id == client_id))).scalar_one_or_none()
        return Client.model_validate(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # With another scheme the host is only text, and the approval page would name a place the user never goes to.
        if not all(u.scheme == "https" or (u.scheme == "http" and u.host in LOOPBACK)
                   for u in client_info.redirect_uris or []):
            raise RegistrationError("invalid_redirect_uri", "use https, or http to the user's own device")
        info = client_info.model_dump(mode="json", exclude_none=True)
        if len(json.dumps(info)) > MAX_INFO:
            raise RegistrationError("invalid_client_metadata", "the client metadata is too long")
        async with self.engine.begin() as conn:
            waiting = (await conn.execute(select(func.count()).select_from(oauth_clients).where(
                oauth_clients.c.approved_at.is_(None)))).scalar_one()
            if waiting < MAX_UNAPPROVED:
                await conn.execute(oauth_clients.insert().values(id=client_info.client_id, info=info, created_at=now()))
                return
        # After the block: the SDK's errors are frozen, and `async with` can't pass one through.
        raise RegistrationError("invalid_client_metadata", "too many apps await approval; try again tomorrow")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != self.resource:
            raise AuthorizeError("invalid_target", f"this server only grants access to {self.resource}")
        asked = {"client_id": client.client_id, "code_challenge": params.code_challenge, "state": params.state,
                 "redirect_uri": str(params.redirect_uri) if params.redirect_uri_provided_explicitly else None}
        return f"{self.url}/ui/connect?{urlencode({k: v for k, v in asked.items() if v is not None})}"

    async def approve(self, user_id: int, client: Client, code_challenge: str, redirect_uri: str | None) -> str:
        async with self.engine.begin() as conn:
            await conn.execute(update(oauth_clients).where(oauth_clients.c.id == client.client_id)
                               .values(approved_at=now()))
            await conn.execute(audit_log.insert().values(at=now(), by=user_id, op="connect", detail={
                "client": client.client_id, "app": client.client_name}))
            return await accounts.issue(conn, user_id, "oauth_code", CODE_TTL, client_id=client.client_id,
                                        detail={"code_challenge": code_challenge, "redirect_uri": redirect_uri})

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        async with self.engine.connect() as conn:
            row = await _find(conn, "oauth_code", client, authorization_code)
        if row is None or row.revoked_at is not None:
            return None
        given = row.detail["redirect_uri"]
        return AuthorizationCode(
            code=authorization_code, scopes=[], client_id=client.client_id,
            expires_at=float("inf"),  # an expired one isn't found
            code_challenge=row.detail["code_challenge"], redirect_uri_provided_explicitly=given is not None,
            redirect_uri=client.validate_redirect_uri(AnyUrl(given) if given else None))

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        async with self.engine.begin() as conn:
            if user_id := await accounts.consume(conn, authorization_code.code, "oauth_code"):
                return await _tokens(conn, user_id, client.client_id)
        raise TokenError("invalid_grant", "authorization code was already used")

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        async with self.engine.begin() as conn:
            row = await _find(conn, "oauth_refresh", client, refresh_token)
            if row is None:
                return None
            if row.replaced:  # long since replaced, so this copy or its replacement was stolen
                await accounts.disconnect(conn, row.user_id, client.client_id)
                return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=[])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        async with self.engine.begin() as conn:
            if row := await _find(conn, "oauth_refresh", client, refresh_token.token):
                await accounts.consume(conn, refresh_token.token, "oauth_refresh")
                return await _tokens(conn, row.user_id, client.client_id)
        raise TokenError("invalid_grant", "the user disconnected this app")

    async def load_access_token(self, token: str) -> AccessToken | None:
        raise NotImplementedError("Cairn's own middleware checks access tokens")

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        raise NotImplementedError("the revocation endpoint is off")


async def _find(conn: AsyncConnection, kind: str, client: OAuthClientInformationFull, token: str) -> Row[Any] | None:
    c = credentials.c
    return (await conn.execute(
        select(c.user_id, c.detail, c.revoked_at, (c.revoked_at < now() - REPLACED_TTL).label("replaced"))
        .join(users, users.c.id == c.user_id)
        .where(c.sha256 == accounts.hash_token(token), c.kind == kind, c.client_id == client.client_id,
               c.expires_at > now(), users.c.active))).first()


async def _tokens(conn: AsyncConnection, user_id: int, client_id: str) -> OAuthToken:
    return OAuthToken(
        access_token=await accounts.issue(conn, user_id, "oauth_access", ACCESS_TTL, client_id=client_id,
                                          scopes={"no_admin": True}),
        refresh_token=await accounts.issue(conn, user_id, "oauth_refresh", REFRESH_TTL, client_id=client_id),
        expires_in=int(ACCESS_TTL.total_seconds()))
