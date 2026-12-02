"""OAuth 2.1 authorization server for MCP clients (claude.ai / Claude Desktop custom connectors).

Flow: client registers (DCR) -> /authorize -> our login + consent page -> code -> /token.
Access and refresh tokens never expire (expires_in is omitted); they are revoked from the dashboard.
Static API tokens created on the dashboard are accepted by the same verifier (for Claude Code etc.).
"""

from __future__ import annotations

import time

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from .db import Store

SCOPE = "instagram"


class AgentOAuthProvider:
    def __init__(self, store: Store, public_url: str):
        self.store = store
        self.public_url = public_url.rstrip("/")

    # ---- clients
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        info = self.store.get_client(client_id)
        return OAuthClientInformationFull.model_validate(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.store.save_client(client_info.client_id, client_info.model_dump(mode="json", exclude_none=True))

    # ---- authorization
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        req_id = self.store.save_pending({
            "client_id": client.client_id,
            "client_name": client.client_name or client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "state": params.state,
            "scopes": params.scopes or [SCOPE],
            "code_challenge": params.code_challenge,
            "resource": params.resource,
        })
        return f"{self.public_url}/oauth/consent?req={req_id}"

    def approve(self, req_id: str, user_id: str) -> str:
        """Called by the consent page. Returns the client redirect URL carrying the code."""
        pending = self.store.get_pending(req_id)
        if not pending:
            raise AuthorizeError("invalid_request", "Authorization request expired; start again from your app.")
        self.store.delete_pending(req_id)
        code = self.store.save_code({
            "client_id": pending["client_id"],
            "user_id": user_id,
            "redirect_uri": pending["redirect_uri"],
            "redirect_uri_provided_explicitly": pending["redirect_uri_provided_explicitly"],
            "scopes": pending["scopes"],
            "code_challenge": pending["code_challenge"],
            "resource": pending.get("resource"),
        })
        return construct_redirect_uri(pending["redirect_uri"], code=code, state=pending.get("state"))

    def deny(self, req_id: str) -> str | None:
        pending = self.store.get_pending(req_id)
        if not pending:
            return None
        self.store.delete_pending(req_id)
        return construct_redirect_uri(pending["redirect_uri"], error="access_denied",
                                      error_description="The user denied access.", state=pending.get("state"))

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        rec = self.store.get_code(authorization_code)
        if not rec or rec["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=rec["scopes"],
            expires_at=float(rec["expires_at"]),
            client_id=rec["client_id"],
            code_challenge=rec["code_challenge"],
            redirect_uri=AnyUrl(rec["redirect_uri"]),
            redirect_uri_provided_explicitly=rec["redirect_uri_provided_explicitly"],
            resource=rec.get("resource"),
            subject=rec["user_id"],
        )

    def _issue(self, client: OAuthClientInformationFull, user_id: str, scopes: list[str],
               resource: str | None) -> OAuthToken:
        import uuid

        pair = uuid.uuid4().hex
        name = client.client_name or client.client_id
        access, _ = self.store.create_token(user_id, name, kind="oauth_access", client_id=client.client_id,
                                            scopes=scopes, pair_id=pair, resource=resource)
        refresh, _ = self.store.create_token(user_id, name, kind="oauth_refresh", client_id=client.client_id,
                                             scopes=scopes, pair_id=pair, resource=resource)
        # expires_in omitted on purpose: the access token never expires.
        return OAuthToken(access_token=access, token_type="Bearer", scope=" ".join(scopes), refresh_token=refresh)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        rec = self.store.get_code(authorization_code.code)
        self.store.delete_code(authorization_code.code)  # single use
        if not rec or rec["expires_at"] < time.time():
            raise TokenError("invalid_grant", "Authorization code expired or already used.")
        if not self.store.get_user(rec["user_id"]):
            raise TokenError("invalid_grant", "User no longer exists.")
        return self._issue(client, rec["user_id"], authorization_code.scopes, authorization_code.resource)

    # ---- refresh
    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        found = self.store.find_token(refresh_token, ("oauth_refresh",))
        if not found or found[0]["client_id"] != client.client_id:
            return None
        tok, user = found
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=tok["scopes"],
                            expires_at=None, resource=tok.get("resource"), subject=user["id"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        self.store.revoke_raw(refresh_token.token)  # rotate: old access+refresh pair is revoked
        return self._issue(client, refresh_token.subject, scopes or refresh_token.scopes, refresh_token.resource)

    # ---- access tokens (OAuth-issued or dashboard API tokens)
    async def load_access_token(self, token: str) -> AccessToken | None:
        found = self.store.find_token(token, ("oauth_access", "api"))
        if not found:
            return None
        tok, user = found
        return AccessToken(token=token, client_id=tok.get("client_id") or f"api-token:{tok['id']}",
                           scopes=tok.get("scopes") or [SCOPE], expires_at=None,
                           resource=tok.get("resource"), subject=user["id"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.store.revoke_raw(token.token)
