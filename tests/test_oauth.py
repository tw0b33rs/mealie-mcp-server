"""The login in front of the HTTP transport, end to end over ASGI."""

import asyncio
import base64
import hashlib
import json
import re
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

import server as server_module
from oauth import DEFAULT_REDIRECT_URIS, MealieLogin
from oauth.provider import MAX_LOGIN_FAILURES, redirect_uri_allowed

BASE = "https://mcp.example.com"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


class FakeMealie:
    """Mealie with one household member, one locked user and one outsider.

    Issues API tokens to users and records which credential reached the tag list.
    """

    USERS = {"service": "home", "alice": "home", "guest": "elsewhere"}

    def __init__(self):
        self.issued: list[str] = []
        self.revoked: set[str] = set()
        self.tag_requests: list[str] = []

    def _identity(self, authorization):
        credential = authorization.removeprefix("Bearer ")
        if credential == "api-key":
            return "service"
        if credential.startswith("jwt-"):
            return credential.removeprefix("jwt-")
        if credential in self.issued and credential not in self.revoked:
            return credential.split("-")[1]
        return None

    def __call__(self, request):
        path = request.url.path
        if path == "/api/app/about":
            return httpx.Response(200, json={})
        if path == "/api/auth/token":
            form = parse_qs(request.content.decode())
            username, password = form["username"][0], form.get("password", [""])[0]
            if username == "locked":
                return httpx.Response(423)
            if username == "broken":
                return httpx.Response(500)
            if password != "right":
                return httpx.Response(401)
            return httpx.Response(
                200, json={"access_token": f"jwt-{username}"}, headers={"Set-Cookie": "session=x"}
            )
        assert "cookie" not in request.headers
        user = self._identity(request.headers.get("authorization", ""))
        if user is None:
            return httpx.Response(401)
        if path == "/api/users/self":
            return httpx.Response(
                200,
                json={"id": f"id-{user}", "username": user, "householdId": self.USERS[user],
                      "admin": False},
            )
        if path == "/api/users/api-tokens":
            assert request.method == "POST"
            assert request.headers["authorization"] == f"Bearer jwt-{user}"
            assert json.loads(request.content) == {"name": "KI-Chats"}
            token = f"key-{user}-{len(self.issued) + 1}"
            self.issued.append(token)
            return httpx.Response(201, json={"name": "KI-Chats", "id": "t1", "token": token})
        assert path == "/api/organizers/tags", path
        self.tag_requests.append(request.headers["authorization"])
        return httpx.Response(200, json={"page": 1, "per_page": 50, "total": 0, "items": []})


@asynccontextmanager
async def running_server(monkeypatch, tmp_path, mealie):
    """The server behind its login, in front of the given fake Mealie."""
    transport = httpx.MockTransport(mealie)
    real_client = httpx.Client
    monkeypatch.setattr(
        "mealie.client.httpx.Client", lambda **kw: real_client(transport=transport, **kw)
    )
    monkeypatch.setattr(
        server_module, "MealieLogin", lambda url, key: MealieLogin(url, key, transport)
    )
    config = server_module.ServerConfig(
        base_url="http://mealie.invalid",
        api_key="api-key",
        transport="streamable-http",
        host="0.0.0.0",
        public_url=BASE,
        auth_db=str(tmp_path / "oauth.sqlite3"),
    )
    mcp = server_module.create_server(config)
    mcp.settings.json_response = True
    app = mcp.streamable_http_app()
    started, stop = asyncio.Event(), asyncio.Event()

    async def serve():
        # The session manager must be entered and left by the same task.
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    server = asyncio.create_task(serve())
    await started.wait()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        client.provider = mcp._oauth
        client.mealie = mealie
        yield client
    stop.set()
    await server
    mcp._oauth.store.close()


@pytest.fixture
async def http(monkeypatch, tmp_path):
    async with running_server(monkeypatch, tmp_path, FakeMealie()) as client:
        yield client


async def _register(http, **overrides):
    body = {
        "client_name": "Claude",
        "redirect_uris": [CLAUDE],
        "token_endpoint_auth_method": "none",
        **overrides,
    }
    return await http.post("/register", json=body)


async def _start(http, client_id, **overrides):
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CLAUDE,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "state-1",
        "resource": f"{BASE}/mcp",
        **overrides,
    }
    return await http.get("/authorize", params={k: v for k, v in params.items() if v is not None})


def _query(location):
    return {key: values[0] for key, values in parse_qs(urlsplit(location).query).items()}


async def _login(http, login_id, username="alice", password="right"):
    return await http.post(
        "/login", data={"id": login_id, "username": username, "password": password}
    )


async def _code(http, client_id):
    login_id = _query((await _start(http, client_id)).headers["location"])["id"]
    return _query((await _login(http, login_id)).headers["location"])["code"]


async def _exchange(http, client_id, code, **overrides):
    data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": CLAUDE,
        "code_verifier": VERIFIER,
        **overrides,
    }
    return await http.post("/token", data=data)


async def _refresh(http, client_id, token):
    return await http.post(
        "/token",
        data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": token},
    )


async def _connect(http):
    client_id = (await _register(http)).json()["client_id"]
    tokens = (await _exchange(http, client_id, await _code(http, client_id))).json()
    return client_id, tokens


async def _call(http, token=None, message=INITIALIZE):
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return await http.post("/mcp", json=message, headers=headers)


async def test_unauthenticated_calls_point_to_the_login(http):
    for token in (None, "wrong"):
        response = await _call(http, token)
        assert response.status_code == 401
        url = re.search(r'resource_metadata="([^"]+)"', response.headers["www-authenticate"])[1]
    resource = (await http.get(url)).json()
    assert resource["resource"] == f"{BASE}/mcp"
    assert resource["authorization_servers"] == [BASE]
    metadata = (await http.get("/.well-known/oauth-authorization-server")).json()
    assert metadata["issuer"] == BASE
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert metadata["authorization_response_iss_parameter_supported"] is True
    assert "offline_access" in metadata["scopes_supported"]
    assert "none" in metadata["token_endpoint_auth_methods_supported"]


async def test_full_login_gives_access(http):
    client_id = (await _register(http)).json()["client_id"]
    response = await _start(http, client_id)
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{BASE}/login?id=")

    page = await http.get(location)
    assert page.status_code == 200
    assert "Claude" in page.text and "claude.ai" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"

    login_id = _query(location)["id"]
    callback = await _login(http, login_id)
    assert callback.status_code == 303
    assert callback.headers["location"].startswith(CLAUDE + "?")
    answer = _query(callback.headers["location"])
    assert (answer["state"], answer["iss"]) == ("state-1", BASE)

    tokens = (await _exchange(http, client_id, answer["code"])).json()
    assert tokens["token_type"] == "Bearer"
    response = await _call(http, tokens["access_token"])
    assert response.status_code == 200
    assert '"name":"mealie"' in response.text
    # The login cannot be replayed.
    assert (await _login(http, login_id)).status_code == 400


async def test_remote_users_cannot_read_server_files(http):
    _, tokens = await _connect(http)
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    tools = (await _call(http, tokens["access_token"], listing)).json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert "create_recipe" in names
    assert not [name for name in names if name.endswith("_file")]
    for tool in tools:
        assert not [p for p in tool["inputSchema"]["properties"] if "path" in p]


async def test_only_hashes_are_stored(http):
    client_id, tokens = await _connect(http)
    code = await _code(http, client_id)
    dump = "\n".join(http.provider.store._db.iterdump())
    secrets = (tokens["access_token"], tokens["refresh_token"], code, "right", "key-alice-1")
    for secret in secrets:
        assert secret not in dump


LIST_TAGS = {
    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
    "params": {"name": "get_tags", "arguments": {}},
}


async def test_tools_act_as_the_logged_in_user(http):
    _, tokens = await _connect(http)
    result = (await _call(http, tokens["access_token"], LIST_TAGS)).json()["result"]
    assert result["isError"] is False
    # Mealie names the user, not the server's own account, as the author.
    assert http.mealie.tag_requests == ["Bearer key-alice-1"]


async def test_a_new_login_reuses_the_users_token(http):
    await _connect(http)
    _, tokens = await _connect(http)
    assert http.mealie.issued == ["key-alice-1"]
    await _call(http, tokens["access_token"], LIST_TAGS)
    assert http.mealie.tag_requests == ["Bearer key-alice-1"]


async def test_logins_without_a_user_token_must_log_in_again(http):
    client_id, tokens = await _connect(http)
    http.provider.store._db.execute("DELETE FROM mealie_tokens")
    assert (await _call(http, tokens["access_token"])).status_code == 401
    assert (await _refresh(http, client_id, tokens["refresh_token"])).status_code == 400
    assert http.mealie.tag_requests == []


async def test_a_token_deleted_in_mealie_ends_the_login(http):
    _, tokens = await _connect(http)
    http.mealie.revoked.add("key-alice-1")
    result = (await _call(http, tokens["access_token"], LIST_TAGS)).json()["result"]
    assert result["isError"] is True
    assert "reconnect" in result["content"][0]["text"]
    assert http.mealie.tag_requests == []
    assert (await _call(http, tokens["access_token"])).status_code == 401
    # Logging in again gets a fresh token.
    _, tokens = await _connect(http)
    await _call(http, tokens["access_token"], LIST_TAGS)
    assert http.mealie.tag_requests == ["Bearer key-alice-2"]


@pytest.mark.parametrize(
    "username,password,status",
    [("alice", "wrong", 401), ("alice", "", 401), ("locked", "right", 423),
     ("guest", "right", 403), ("broken", "right", 502)],
)
async def test_rejected_logins_get_no_code(http, username, password, status):
    client_id = (await _register(http)).json()["client_id"]
    login_id = _query((await _start(http, client_id)).headers["location"])["id"]
    response = await _login(http, login_id, username, password)
    assert response.status_code == status
    assert "location" not in response.headers
    assert 'role="alert"' in response.text
    # A typo does not end the login.
    assert (await _login(http, login_id)).status_code == 303


async def test_login_ends_after_too_many_failures(http):
    client_id = (await _register(http)).json()["client_id"]
    login_id = _query((await _start(http, client_id)).headers["location"])["id"]
    statuses = [(await _login(http, login_id, password="x")).status_code
                for _ in range(MAX_LOGIN_FAILURES)]
    assert statuses == [401] * (MAX_LOGIN_FAILURES - 1) + [400]
    assert (await _login(http, login_id)).status_code == 400


async def test_login_page_escapes_client_and_user_input(http):
    attack = '"><script>alert(1)</script>'
    client_id = (await _register(http, client_name=attack)).json()["client_id"]
    location = (await _start(http, client_id)).headers["location"]
    assert "<script" not in (await http.get(location)).text
    response = await _login(http, _query(location)["id"], attack, "wrong")
    assert "<script" not in response.text


@pytest.mark.parametrize("login_id", ["", "unknown"])
async def test_unknown_logins_are_rejected(http, login_id):
    assert (await http.get("/login", params={"id": login_id})).status_code == 400
    assert (await _login(http, login_id)).status_code == 400


async def test_foreign_redirects_are_rejected(http):
    response = await _register(http, redirect_uris=[CLAUDE, "https://evil.example/cb"])
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"
    client_id = (await _register(http)).json()["client_id"]
    response = await _start(http, client_id, redirect_uri="https://evil.example/cb")
    assert response.status_code == 400
    assert "location" not in response.headers


@pytest.mark.parametrize(
    "uri,allowed",
    [
        (CLAUDE, True),
        ("https://chatgpt.com/connector_platform_oauth_redirect", True),
        ("https://chatgpt.com/connector/oauth/AbC-123_x", True),
        ("https://oauth-redirect.googleusercontent.com/r/project-1", True),
        ("https://antigravity.google/oauth-callback", True),
        ("http://claude.ai/api/mcp/auth_callback", False),
        (CLAUDE + "/x", False),
        (CLAUDE + "?next=evil", False),
        ("https://claude.ai.evil.example/api/mcp/auth_callback", False),
        ("https://chatgpt.com/connector/oauth/", False),
        ("https://chatgpt.com/connector/oauth/../../evil", False),
        ("https://chatgpt.com/connector/oauth/%2e%2e/evil", False),
        ("https://chatgpt.com/connector/oauth/x?a=b", False),
        ("https://chatgpt.com/connector/oauth/x#a", False),
        ("http://localhost:1234/callback", False),
    ],
)
def test_redirect_allowlist(uri, allowed):
    assert redirect_uri_allowed(uri, DEFAULT_REDIRECT_URIS) is allowed


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"grant_types": ["authorization_code"]},
        {"scope": "openid profile", "token_endpoint_auth_method": "client_secret_basic"},
        {"token_endpoint_auth_method": None},
    ],
)
async def test_registration_accepts_common_client_shapes(http, overrides):
    response = await _register(http, **overrides)
    assert response.status_code == 201
    client = response.json()
    secret = {"client_secret": client["client_secret"]} if client.get("client_secret") else {}
    assert bool(secret) is ("token_endpoint_auth_method" in overrides)
    start = await _start(http, client["client_id"], scope="mealie offline_access openid")
    login_id = _query(start.headers["location"])["id"]
    code = _query((await _login(http, login_id)).headers["location"])["code"]
    tokens = await _exchange(http, client["client_id"], code, **secret)
    assert tokens.status_code == 200
    assert tokens.json()["scope"] == "mealie offline_access"
    assert (await _call(http, tokens.json()["access_token"])).status_code == 200


@pytest.mark.parametrize("content", [b"", b"[]", b"{", b'{"redirect_uris": []}'])
async def test_malformed_registrations_are_rejected(http, content):
    assert (await http.post("/register", content=content)).status_code == 400


async def test_client_secret_is_checked(http):
    client = (await _register(http, token_endpoint_auth_method="client_secret_post")).json()
    code = await _code(http, client["client_id"])
    for secret in ({}, {"client_secret": "wrong"}):
        assert (await _exchange(http, client["client_id"], code, **secret)).status_code == 401


async def test_code_is_bound_and_single_use(http):
    client_id = (await _register(http)).json()["client_id"]
    other_id = (await _register(http)).json()["client_id"]
    code = await _code(http, client_id)
    assert (await _exchange(http, other_id, code)).status_code == 400
    assert (await _exchange(http, client_id, code, code_verifier="x" * 64)).status_code == 400
    assert (await _exchange(http, client_id, code)).status_code == 200
    response = await _exchange(http, client_id, code)
    assert response.json()["error"] == "invalid_grant"


async def test_pkce_is_mandatory_and_errors_name_the_issuer(http):
    client_id = (await _register(http)).json()["client_id"]
    for overrides in (
        {"code_challenge": None},
        {"code_challenge_method": "plain"},
        {"resource": "https://other.example/mcp"},
    ):
        location = (await _start(http, client_id, **overrides)).headers["location"]
        assert location.startswith(CLAUDE + "?")
        answer = _query(location)
        assert answer["error"] == "invalid_request"
        assert (answer["iss"], answer["state"]) == (BASE, "state-1")


async def _age(http, seconds):
    """Let time pass by moving every stored timestamp into the past."""
    db = http.provider.store._db
    for table in ("logins", "codes", "tokens"):
        db.execute(f"UPDATE {table} SET expires_at = expires_at - ?", (seconds,))
    db.execute("UPDATE tokens SET rotated_at = rotated_at - ?", (seconds,))
    db.execute("UPDATE clients SET created_at = created_at - ?", (seconds,))


async def test_access_expires_and_refreshes(http):
    client_id, first = await _connect(http)
    await _age(http, 3601)
    assert (await _call(http, first["access_token"])).status_code == 401
    second = (await _refresh(http, client_id, first["refresh_token"])).json()
    assert (await _call(http, second["access_token"])).status_code == 200
    # An access token is no refresh token and the other way round.
    assert (await _refresh(http, client_id, second["access_token"])).status_code == 400
    assert (await _call(http, second["refresh_token"])).status_code == 401
    await _age(http, 91 * 24 * 3600)
    response = await _refresh(http, client_id, second["refresh_token"])
    assert response.json()["error"] == "invalid_grant"


async def test_repeated_refresh_is_tolerated_briefly_then_ends_the_login(http):
    client_id, first = await _connect(http)
    second = (await _refresh(http, client_id, first["refresh_token"])).json()
    assert (await _refresh(http, client_id, first["refresh_token"])).status_code == 200
    await _age(http, 120)
    assert (await _refresh(http, client_id, first["refresh_token"])).status_code == 400
    assert (await _call(http, second["access_token"])).status_code == 401
    assert (await _refresh(http, client_id, second["refresh_token"])).status_code == 400


async def test_refresh_token_is_bound_to_its_client(http):
    _, tokens = await _connect(http)
    other_id = (await _register(http)).json()["client_id"]
    assert (await _refresh(http, other_id, tokens["refresh_token"])).status_code == 400


async def test_expired_login_and_code(http):
    client_id = (await _register(http)).json()["client_id"]
    login_id = _query((await _start(http, client_id)).headers["location"])["id"]
    code = await _code(http, client_id)
    await _age(http, 601)
    assert (await _login(http, login_id)).status_code == 400
    assert (await _exchange(http, client_id, code)).json()["error"] == "invalid_grant"


async def test_revocation_ends_the_login(http):
    client_id, tokens = await _connect(http)
    for token, status in (("unknown", 200), (tokens["refresh_token"], 401)):
        response = await http.post("/revoke", data={"client_id": client_id, "token": token})
        assert response.status_code == 200
        assert (await _call(http, tokens["access_token"])).status_code == status


async def test_abandoned_registrations_are_cleaned_up(http, monkeypatch):
    used_id, _ = await _connect(http)
    stale_id = (await _register(http)).json()["client_id"]
    await _age(http, 25 * 3600)
    monkeypatch.setattr("oauth.store._MAX_UNUSED_CLIENTS", 3)
    fresh = [(await _register(http)).json()["client_id"] for _ in range(6)]
    store = http.provider.store
    store.purge()
    assert store.get_client(used_id) and not store.get_client(stale_id)
    assert [bool(store.get_client(c)) for c in fresh] == [False] * 3 + [True] * 3


async def test_logins_survive_a_restart(http, tmp_path):
    from oauth import MealieOAuthProvider, OAuthStore

    _, tokens = await _connect(http)
    path = tmp_path / "oauth.sqlite3"
    assert path.stat().st_mode & 0o777 == 0o600
    reopened = MealieOAuthProvider(OAuthStore(str(path), "api-key"), BASE)
    access = await reopened.load_access_token(tokens["access_token"])
    assert access.subject == "alice" and access.expires_at > time.time()
    assert reopened.mealie_token("alice") == "key-alice-1"
    reopened.store.close()
    # A new server key cannot open the stored Mealie tokens.
    rekeyed = OAuthStore(str(path), "another-key")
    assert rekeyed.get_mealie_token("alice") is None
    rekeyed.close()


@pytest.mark.parametrize(
    "env,message",
    [
        ({"MCP_HOST": "0.0.0.0"}, "Refusing to serve without a login"),
        ({"MCP_HOST": "0.0.0.0", "MCP_TRANSPORT": "sse"}, "Refusing to serve"),
        ({"MCP_PUBLIC_URL": "http://mcp.example.com"}, "must use https"),
        ({"MCP_PUBLIC_URL": "https://mcp.example.com/mcp"}, "without a path"),
        ({"MCP_PUBLIC_URL": BASE, "MCP_TRANSPORT": "sse"}, "requires MCP_TRANSPORT"),
        ({"MCP_PUBLIC_URL": BASE, "MEALIE_ENABLE_AI_IMPORT": "true"}, "reads local files"),
        ({"MCP_ALLOW_UNAUTHENTICATED": "yes", "MCP_HOST": "0.0.0.0"}, "must be true or false"),
    ],
)
def test_unsafe_configuration_refuses_to_start(monkeypatch, env, message):
    monkeypatch.setattr(server_module, "load_dotenv", lambda: None)
    base = {"MEALIE_BASE_URL": "http://m", "MEALIE_API_KEY": "k", "MCP_TRANSPORT": "streamable-http"}
    for name in ("MCP_HOST", "MCP_PUBLIC_URL", "MCP_ALLOW_UNAUTHENTICATED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {**base, **env}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=message):
        server_module.ServerConfig.from_environment()
