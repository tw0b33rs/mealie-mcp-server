"""HTTP routes that complete or replace the MCP SDK's OAuth endpoints."""

import json
import logging
import secrets
from html import escape
from urllib.parse import urlencode

from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import construct_redirect_uri
from mcp.server.auth.routes import cors_middleware
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route, request_response

from .login import MealieLogin
from .provider import MAX_LOGIN_FAILURES, SCOPE, SUPPORTED_SCOPES, MealieOAuthProvider

logger = logging.getLogger("mealie-mcp")

_MAX_BODY = 32 * 1024

_FAILURES = {
    "invalid": (401, "Benutzername oder Passwort ist falsch."),
    "locked": (
        423,
        "Dieses Konto ist nach zu vielen Fehlversuchen vorübergehend gesperrt. "
        "Ein Admin kann es in Mealie wieder freigeben.",
    ),
    "other_household": (403, "Dieses Konto gehört nicht zu diesem Haushalt."),
    "unavailable": (502, "Mealie ist gerade nicht erreichbar. Bitte später noch einmal versuchen."),
}

_STYLE = """
:root{color-scheme:light dark;--bg:#f6f3ef;--card:#fff;--text:#2b2622;--muted:#6d645c;
--line:#d9d1c8;--accent:#3F7F6E;--on-accent:#fff;--error:#b3261e}
@media(prefers-color-scheme:dark){:root{--bg:#1b1816;--card:#262220;--text:#f1ebe5;
--muted:#b3a89e;--line:#4a423c;--accent:#7FC4AE;--on-accent:#1b1816;--error:#ffb4ab}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:1rem;background:var(--bg);
color:var(--text);font:1rem/1.5 system-ui,sans-serif}
main{width:100%;max-width:24rem;background:var(--card);border:1px solid var(--line);
border-radius:.75rem;padding:1.5rem}
h1{margin:0 0 .5rem;font-size:1.375rem;line-height:1.25}
p{margin:0 0 1rem}
.hint{color:var(--muted);font-size:.875rem;margin:1rem 0 0}
.error{color:var(--error);font-weight:600}
label{display:block;margin:0 0 .25rem;font-weight:600}
input{width:100%;margin:0 0 1rem;padding:.75rem;font:inherit;color:inherit;background:transparent;
border:1px solid var(--line);border-radius:.5rem}
button{width:100%;padding:.75rem;font:inherit;font-weight:600;color:var(--on-accent);
background:var(--accent);border:0;border-radius:.5rem;cursor:pointer}
input:focus-visible,button:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
strong{overflow-wrap:anywhere}
"""


def auth_settings(provider: MealieOAuthProvider) -> AuthSettings:
    return AuthSettings(
        issuer_url=provider.issuer,
        resource_server_url=provider.resource,
        validate_token_resource=True,
        required_scopes=[SCOPE],
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )


def _page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    html = (
        '<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{escape(title)}</title><style nonce="{nonce}">{_STYLE}</style></head>'
        f"<body><main><h1>{escape(title)}</h1>{body}</main></body></html>"
    )
    return HTMLResponse(
        html,
        status_code,
        headers={
            "Cache-Control": "no-store",
            # No form-action: Chrome would also apply it to the redirect back to the client.
            "Content-Security-Policy": (
                f"default-src 'none'; style-src 'nonce-{nonce}'; "
                "base-uri 'none'; frame-ancestors 'none'"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex",
        },
    )


def _expired() -> HTMLResponse:
    return _page(
        "Anmeldung abgelaufen",
        "<p>Bitte starte die Verbindung in deinem Chatbot noch einmal.</p>",
        400,
    )


def _login_page(
    login_id: str, name: str, host: str, error: str = "", username: str = "", status: int = 200
) -> HTMLResponse:
    # The name is chosen by whoever registered the client; only the host is checked.
    app = f"„{escape(name[:60])}“ " if name else ""
    message = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
    focus = "password" if username else "username"
    return _page(
        "Mit Mealie anmelden",
        f"<p>{app}<strong>({escape(host)})</strong> möchte eure Rezepte, den Wochenplan und die "
        f"Einkaufslisten lesen und ändern.</p>{message}"
        '<form method="post" action="/login">'
        f'<input type="hidden" name="id" value="{escape(login_id)}">'
        '<label for="username">Benutzername oder E-Mail</label>'
        '<input id="username" name="username" autocomplete="username" autocapitalize="none" '
        f'spellcheck="false" required value="{escape(username)}"'
        f'{" autofocus" if focus == "username" else ""}>'
        '<label for="password">Passwort</label>'
        '<input id="password" name="password" type="password" autocomplete="current-password" '
        f'required{" autofocus" if focus == "password" else ""}>'
        "<button>Anmelden und verbinden</button></form>"
        '<p class="hint">Melde dich nur an, wenn du diese Verbindung gerade selbst gestartet '
        "hast.</p>",
        status,
    )


def _with_body(request: Request, body: bytes) -> Request:
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(request.scope, receive)


def oauth_routes(provider: MealieOAuthProvider, login: MealieLogin) -> list[Route]:
    """Routes that take precedence over the SDK's own OAuth routes."""
    server_metadata = {
        "issuer": provider.issuer,
        "authorization_endpoint": f"{provider.issuer}/authorize",
        "token_endpoint": f"{provider.issuer}/token",
        "registration_endpoint": f"{provider.issuer}/register",
        "revocation_endpoint": f"{provider.issuer}/revoke",
        "scopes_supported": SUPPORTED_SCOPES,
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "code_challenge_methods_supported": ["S256"],
        "authorization_response_iss_parameter_supported": True,
    }
    resource_metadata = {
        "resource": provider.resource,
        "resource_name": "Mealie",
        "authorization_servers": [provider.issuer],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
    }
    registration = RegistrationHandler(
        provider, ClientRegistrationOptions(enabled=True, default_scopes=SUPPORTED_SCOPES)
    )
    authorization = AuthorizationHandler(provider)
    revocation = RevocationHandler(provider, ClientAuthenticator(provider))

    async def get_server_metadata(request: Request) -> Response:
        return JSONResponse(server_metadata)

    async def get_resource_metadata(request: Request) -> Response:
        return JSONResponse(resource_metadata)

    async def register(request: Request) -> Response:
        # RFC 7591 lets the server replace requested metadata. Doing so accepts clients
        # that ask for less (no refresh tokens) or for other methods than offered here.
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse(
                {"error": "invalid_client_metadata", "error_description": "Expected a JSON object"},
                400,
            )
        body["grant_types"] = ["authorization_code", "refresh_token"]
        body["scope"] = " ".join(SUPPORTED_SCOPES)
        if body.get("token_endpoint_auth_method") != "none":
            body["token_endpoint_auth_method"] = "client_secret_post"
        return await registration.handle(_with_body(request, json.dumps(body).encode()))

    async def revoke(request: Request) -> Response:
        # The SDK insists on the client_secret field, which public clients do not have.
        form = {"client_secret": "", **await request.form()}
        return await revocation.handle(_with_body(request, urlencode(form).encode()))

    async def authorize(request: Request) -> Response:
        response = await authorization.handle(request)
        location = response.headers.get("location")
        if location and not location.startswith(f"{provider.issuer}/login?"):
            # An error sent back to the client also has to name its issuer (RFC 9207).
            response.headers["location"] = construct_redirect_uri(location, iss=provider.issuer)
        return response

    async def show_login(request: Request) -> Response:
        login_id = request.query_params.get("id", "")
        client = provider.describe_login(login_id)
        return _login_page(login_id, *client) if client else _expired()

    async def submit_login(request: Request) -> Response:
        form = await request.form()
        login_id, username, password = (
            value if isinstance(value := form.get(key), str) else ""
            for key in ("id", "username", "password")
        )
        client = provider.describe_login(login_id)
        if client is None:
            return _expired()
        result = await login.authenticate(username.strip(), password, provider.mealie_token)
        if result.failure:
            logger.warning({"operation": "Login rejected", "reason": result.failure})
            if not provider.store.count_login_failure(login_id, MAX_LOGIN_FAILURES):
                return _expired()
            status, message = _FAILURES[result.failure]
            return _login_page(login_id, *client, message, username, status)
        callback = provider.complete_login(login_id, result.username, result.token)
        if callback is None:
            return _expired()
        logger.info({"operation": "Login completed"})
        return RedirectResponse(callback, 303, headers={"Cache-Control": "no-store"})

    def limited(handler):
        return RequestBodyLimitMiddleware(request_response(handler), _MAX_BODY)

    get = ["GET", "OPTIONS"]
    return [
        Route(
            "/.well-known/oauth-authorization-server",
            cors_middleware(get_server_metadata, get),
            methods=get,
        ),
        *(
            Route(path, cors_middleware(get_resource_metadata, get), methods=get)
            for path in (
                "/.well-known/oauth-protected-resource",
                "/.well-known/oauth-protected-resource/mcp",
            )
        ),
        Route("/register", limited(register), methods=["POST"]),
        Route("/authorize", limited(authorize), methods=["GET", "POST"]),
        Route("/revoke", limited(revoke), methods=["POST"]),
        Route("/login", show_login, methods=["GET"]),
        Route("/login", limited(submit_login), methods=["POST"]),
    ]
