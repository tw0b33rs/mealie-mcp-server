"""OAuth authorization server logic on top of the MCP SDK's handlers."""

import secrets
import time
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .store import OAuthStore

SCOPE = "mealie"
SUPPORTED_SCOPES = [SCOPE, "offline_access"]

LOGIN_SECONDS = 10 * 60
CODE_SECONDS = 5 * 60
ACCESS_SECONDS = 60 * 60
REFRESH_SECONDS = 90 * 24 * 3600
# A client may lose the answer to a refresh and repeat it. Later reuse of a
# rotated token means it leaked, and ends the whole login.
ROTATION_GRACE_SECONDS = 60
MAX_LOGIN_FAILURES = 5

# Callbacks documented by the vendors. A trailing "*" matches the rest of the path.
DEFAULT_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
    "https://antigravity.google/oauth-callback",
    "https://oauth-redirect.googleusercontent.com/r/*",
    "https://oauth-redirect.googleusercontent.com/a/*",
)


def redirect_uri_allowed(uri: str, allowed: tuple[str, ...]) -> bool:
    for pattern in allowed:
        if uri == pattern:
            return True
        if pattern.endswith("*"):
            prefix, rest = pattern[:-1], uri[len(pattern) - 1 :]
            # Only plain path characters, so the match cannot be walked out of.
            if (
                uri.startswith(prefix)
                and rest
                and ".." not in rest
                and all(c.isascii() and (c.isalnum() or c in "-_./~") for c in rest)
            ):
                return True
    return False


class _Client(OAuthClientInformationFull):
    """Ignores unknown scopes (RFC 6749 section 3.3) instead of rejecting them."""

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        requested = (requested_scope or "").split()
        return [SCOPE] + [s for s in SUPPORTED_SCOPES[1:] if s in requested]


class MealieOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    def __init__(
        self,
        store: OAuthStore,
        public_url: str,
        allowed_redirect_uris: tuple[str, ...] = DEFAULT_REDIRECT_URIS,
    ):
        self.store = store
        self.issuer = public_url.rstrip("/")
        self.resource = f"{self.issuer}/mcp"
        self.allowed_redirect_uris = allowed_redirect_uris

    # Clients

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self.store.get_client(client_id)
        return _Client.model_validate_json(data) if data else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if not redirect_uri_allowed(str(uri), self.allowed_redirect_uris):
                raise RegistrationError("invalid_redirect_uri", "This redirect URI is not allowed")
        self.store.purge()
        self.store.save_client(client_info.client_id, client_info.model_dump_json())

    # Login

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if not redirect_uri_allowed(str(params.redirect_uri), self.allowed_redirect_uris):
            raise AuthorizeError("invalid_request", "This redirect URI is not allowed")
        if params.resource and params.resource.rstrip("/") not in (self.issuer, self.resource):
            raise AuthorizeError("invalid_request", "Unknown resource")
        login_id = secrets.token_urlsafe(32)
        self.store.purge()
        self.store.save_login(
            login_id, client.client_id, params.model_dump(mode="json"), LOGIN_SECONDS
        )
        return f"{self.issuer}/login?id={login_id}"

    def describe_login(self, login_id: str) -> tuple[str, str] | None:
        """Return the client's self-chosen name and the host it gets access on."""
        login = self.store.get_login(login_id)
        if login is None:
            return None
        client_id, params = login
        client = _Client.model_validate_json(self.store.get_client(client_id))
        return client.client_name or "", urlsplit(params["redirect_uri"]).hostname or ""

    def complete_login(self, login_id: str, username: str, mealie_token: str) -> str | None:
        """Turn a successful login into a single-use code; returns the callback URL."""
        login = self.store.get_login(login_id)
        if login is None or not self.store.take_login(login_id):
            return None
        self.store.save_mealie_token(username, mealie_token)
        client_id, data = login
        params = AuthorizationParams.model_validate(data)
        code = secrets.token_urlsafe(32)
        expires_at = int(time.time()) + CODE_SECONDS
        record = AuthorizationCode(
            code="",  # only the hash is stored
            scopes=params.scopes or [SCOPE],
            expires_at=expires_at,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=self.resource,
            subject=username,
        )
        self.store.save_code(code, client_id, record.model_dump_json(), expires_at)
        return construct_redirect_uri(
            str(params.redirect_uri), code=code, state=params.state, iss=self.issuer
        )

    # Tokens

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        data = self.store.get_code(authorization_code, client.client_id)
        if data is None:
            return None
        return AuthorizationCode.model_validate_json(data).model_copy(
            update={"code": authorization_code}
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if not self.store.take_code(authorization_code.code):
            raise TokenError("invalid_grant", "authorization code does not exist")
        grant_id = self.store.create_grant(client.client_id, authorization_code.subject)
        return self._issue(grant_id, authorization_code.scopes)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        row = self.store.get_token(refresh_token, "refresh")
        if row is None or row["client_id"] != client.client_id:
            return None
        if row["rotated_at"] and row["rotated_at"] + ROTATION_GRACE_SECONDS < time.time():
            self.store.revoke_grant(row["grant_id"])
            return None
        if not self.store.has_mealie_token(row["subject"]):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=row["scopes"].split(),
            expires_at=row["expires_at"],
            resource=self.resource,
            subject=row["subject"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        row = self.store.get_token(refresh_token.token, "refresh")
        if row is None:
            raise TokenError("invalid_grant", "refresh token does not exist")
        self.store.mark_rotated(refresh_token.token)
        return self._issue(row["grant_id"], row["scopes"].split())

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.get_token(token, "access")
        # Logins from before users had tokens of their own must log in again, rather
        # than act as the server's own Mealie account.
        if row is None or not self.store.has_mealie_token(row["subject"]):
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=row["scopes"].split(),
            expires_at=row["expires_at"],
            resource=self.resource,
            subject=row["subject"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        kind = "access" if isinstance(token, AccessToken) else "refresh"
        row = self.store.get_token(token.token, kind)
        if row is not None:
            self.store.revoke_grant(row["grant_id"])

    # The Mealie side of a login

    def mealie_token(self, subject: str) -> str | None:
        return self.store.get_mealie_token(subject)

    def forget_user(self, subject: str) -> None:
        self.store.forget_user(subject)

    def _issue(self, grant_id: int, scopes: list[str]) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.store.save_token(access, grant_id, "access", scopes, now + ACCESS_SECONDS)
        self.store.save_token(refresh, grant_id, "refresh", scopes, now + REFRESH_SECONDS)
        return OAuthToken(
            access_token=access,
            expires_in=ACCESS_SECONDS,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )
