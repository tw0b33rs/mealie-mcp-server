import logging
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from image_upload import ImageUploads, PendingUpload, image_upload_routes
from mealie import MealieFetcher
from oauth import (
    DEFAULT_REDIRECT_URIS,
    MealieLogin,
    MealieOAuthProvider,
    OAuthStore,
    auth_settings,
    oauth_routes,
)
from prompts import register_prompts
from tools import register_ai_import_tools, register_all_tools, register_image_upload_tools

logger = logging.getLogger("mealie-mcp")
# These read any path on the server, which is not the machine of a remote user.
_LOCAL_FILE_TOOLS = ("upload_recipe_image_file", "upload_recipe_asset_file")
Transport = Literal["stdio", "sse", "streamable-http"]

INSTRUCTIONS = """\
Mealie holds this household's recipes, its weekly meal plan and the foods it always has
at home.

- Write recipes in the user's language, with metric units.
- When saving a recipe, pass each ingredient as an object with quantity, unit, food and
  note, set servings as a number, and estimate nutrition per serving. Use the plain name
  of the food ("Zwiebel") and put variety and preparation in the note.
- Give every recipe the tags that fit and one category, by name, chosen from get_tags and
  get_categories. A vegan recipe is also vegetarian. Create new ones only when asked to.
- Photos the user attaches to the chat do not reach these tools as arguments. To put
  one on a recipe, use prepare_recipe_image_upload if it is available.
- Bring! is the shopping list. To shop for recipes or the meal plan use send_to_bring,
  not Mealie's own shopping lists.
"""


def _env_flag(name: str) -> bool:
    value = os.getenv(name, "false").strip().lower()
    if value not in ("true", "false"):
        raise ValueError(f"{name} must be true or false")
    return value == "true"


def _is_loopback(host: str) -> bool:
    return host in ("localhost", "::1") or host.startswith("127.")


@dataclass(frozen=True)
class ServerConfig:
    base_url: str = field(repr=False)
    api_key: str = field(repr=False)
    transport: Transport = "stdio"
    host: str = "127.0.0.1"
    port: int = 8765
    log_level: str = "INFO"
    enable_ai_import: bool = False
    public_url: str | None = None
    auth_db: str = "oauth.sqlite3"
    allowed_redirect_uris: tuple[str, ...] = DEFAULT_REDIRECT_URIS

    @classmethod
    def from_environment(cls) -> "ServerConfig":
        load_dotenv()
        ai_import = _env_flag("MEALIE_ENABLE_AI_IMPORT")
        base_url = os.getenv("MEALIE_BASE_URL")
        api_key = os.getenv("MEALIE_API_KEY")
        if not base_url or not api_key:
            raise ValueError(
                "MEALIE_BASE_URL and MEALIE_API_KEY must be set in environment variables."
            )
        transport = os.getenv("MCP_TRANSPORT", "stdio")
        if transport not in ("stdio", "sse", "streamable-http"):
            raise ValueError("MCP_TRANSPORT must be stdio, sse, or streamable-http")
        try:
            port = int(os.getenv("MCP_PORT", "8765"))
        except ValueError:
            raise ValueError("MCP_PORT must be an integer between 1 and 65535") from None
        if not 1 <= port <= 65535:
            raise ValueError("MCP_PORT must be an integer between 1 and 65535")
        level = logging.getLevelNamesMapping().get(
            os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO
        )
        log_level = logging.getLevelName(level)
        if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            log_level = "INFO"
        host = os.getenv("MCP_HOST", "127.0.0.1")
        public_url = os.getenv("MCP_PUBLIC_URL", "").strip().rstrip("/") or None
        if public_url:
            if transport != "streamable-http":
                raise ValueError("MCP_PUBLIC_URL requires MCP_TRANSPORT=streamable-http")
            parts = urlsplit(public_url)
            if parts.scheme != "https" and not _is_loopback(parts.hostname or ""):
                raise ValueError("MCP_PUBLIC_URL must use https")
            if not parts.hostname or parts.path or parts.query or parts.fragment:
                raise ValueError("MCP_PUBLIC_URL must be an origin without a path")
            if ai_import:
                raise ValueError(
                    "MEALIE_ENABLE_AI_IMPORT reads local files and cannot be used with MCP_PUBLIC_URL"
                )
        elif (
            transport != "stdio"
            and not _is_loopback(host)
            and not _env_flag("MCP_ALLOW_UNAUTHENTICATED")
        ):
            raise ValueError(
                "Refusing to serve without a login on a reachable address. Set MCP_PUBLIC_URL, "
                "or MCP_ALLOW_UNAUTHENTICATED=true if something else protects this port."
            )
        redirects = os.getenv("MCP_ALLOWED_REDIRECT_URIS", "").split(",")
        return cls(
            base_url=base_url,
            api_key=api_key,
            transport=transport,
            host=host,
            port=port,
            log_level=log_level,
            enable_ai_import=ai_import,
            public_url=public_url,
            auth_db=os.getenv("MCP_AUTH_DB", "oauth.sqlite3"),
            allowed_redirect_uris=tuple(uri.strip() for uri in redirects if uri.strip())
            or DEFAULT_REDIRECT_URIS,
        )


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler()],
    )
    logger.setLevel(level)


_RECONNECT = (
    "Mealie no longer accepts this login. Ask the user to reconnect this app to the "
    "recipe server and sign in again."
)


class _ClientProvider:
    """The Mealie client the tools act with.

    Behind the login, each request acts with the API token of the user who logged in,
    so Mealie names them as the author of what the tools create. Without a login
    (stdio, a local server) and outside requests, the server's own API key is used.
    """

    def __init__(self, config: ServerConfig | None):
        self.config = config
        self._client: MealieFetcher | None = None
        self._users = 0
        self._logins: MealieOAuthProvider | None = None
        self._user_clients: dict[str, tuple[str, MealieFetcher]] = {}

    def configuration(self) -> ServerConfig:
        if self.config is None:
            self.config = ServerConfig.from_environment()
        return self.config

    def use_logins(self, logins: MealieOAuthProvider) -> None:
        self._logins = logins

    def __getattr__(self, name: str) -> Any:
        if self._client is None:
            raise RuntimeError("Mealie tools require an active server lifespan")
        access = get_access_token() if self._logins else None
        if access is None:
            return getattr(self._client, name)
        return getattr(self._for_user(access.subject), name)

    def _for_user(self, subject: str | None) -> MealieFetcher:
        token = self._logins.mealie_token(subject) if subject else None
        cached = self._user_clients.get(subject) if subject else None
        if cached and cached[0] == token:
            return cached[1]
        if cached:
            del self._user_clients[subject]
            cached[1].close()
        if token is None:
            # The token was sealed with another server key, or the login is gone.
            if subject:
                self._logins.forget_user(subject)
            raise ToolError(_RECONNECT)
        try:
            client = MealieFetcher(self.configuration().base_url, token)
        except httpx.HTTPStatusError as error:
            if error.response.status_code not in (401, 403):
                raise
            # The user deleted the token in Mealie, or the account is gone.
            self._logins.forget_user(subject)
            raise ToolError(_RECONNECT) from None
        self._user_clients[subject] = (token, client)
        return client

    def _close_user_clients(self) -> None:
        clients, self._user_clients = self._user_clients, {}
        for _, client in clients.values():
            client.close()

    @contextmanager
    def acquire(self) -> Iterator[MealieFetcher]:
        if self._client is None:
            config = self.configuration()
            _configure_logging(config.log_level)
            self._client = MealieFetcher(config.base_url, config.api_key)
        self._users += 1
        try:
            yield self._client
        finally:
            self._users -= 1
            if self._users == 0:
                client, self._client = self._client, None
                client.close()
                self._close_user_clients()

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[MealieFetcher]:
        with self.acquire() as client:
            yield client


class _MealieServer(FastMCP):
    def __init__(self, config: ServerConfig | None):
        self.client_provider = _ClientProvider(config)
        self._ai_import_registered = False
        self._oauth: MealieOAuthProvider | None = None
        self.image_uploads: ImageUploads | None = None
        if config and config.public_url:
            self._oauth = MealieOAuthProvider(
                OAuthStore(config.auth_db, config.api_key),
                config.public_url,
                config.allowed_redirect_uris,
            )
            self.client_provider.use_logins(self._oauth)
            self.image_uploads = ImageUploads(config.public_url)

        @asynccontextmanager
        async def lifespan(_: FastMCP) -> AsyncIterator[dict[str, MealieFetcher]]:
            self._configure_optional_tools()
            async with self.client_provider.lifespan() as client:
                yield {"mealie": client}

        super().__init__(
            "mealie",
            instructions=INSTRUCTIONS,
            auth_server_provider=self._oauth,
            auth=auth_settings(self._oauth) if self._oauth else None,
            host=config.host if config else "127.0.0.1",
            port=config.port if config else 8765,
            log_level=config.log_level if config else "INFO",
            lifespan=lifespan,
            # Avoid retaining server-side session state between HTTP requests.
            stateless_http=True,
        )

    def _configure_optional_tools(self) -> None:
        config = self.client_provider.configuration()
        if config.enable_ai_import and not self._ai_import_registered:
            register_ai_import_tools(self, self.client_provider)
            self._ai_import_registered = True

    def run(self, transport: Transport = "stdio", mount_path: str | None = None) -> None:
        config = self.client_provider.configuration()
        self._configure_optional_tools()
        self.settings.host = config.host
        self.settings.port = config.port
        self.settings.log_level = config.log_level
        _configure_logging(config.log_level)
        # Uvicorn consumes ASGI startup exceptions; fail before entering it so
        # unsuccessful health checks also produce a failing console exit status.
        with self.client_provider.acquire():
            super().run(transport=transport, mount_path=mount_path)

    def _application_lifespan(self, app):
        original_lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(application):
            self._configure_optional_tools()
            # SDK lifespans are per MCP session. HTTP also needs an outer owner
            # to check health at startup and keep the client alive between sessions.
            async with self.client_provider.lifespan():
                async with original_lifespan(application) as state:
                    yield state

        app.router.lifespan_context = lifespan
        return app

    def streamable_http_app(self):
        app = super().streamable_http_app()
        if self._oauth:
            config = self.client_provider.configuration()
            # Ahead of the SDK's routes for the same paths.
            app.router.routes[:0] = oauth_routes(
                self._oauth, MealieLogin(config.base_url, config.api_key)
            )
        if self.image_uploads:
            app.router.routes.extend(image_upload_routes(self.image_uploads, self._save_photo))
        return self._application_lifespan(app)

    def _save_photo(self, upload: PendingUpload, data: bytes, extension: str) -> Any:
        # As the user who asked for the address, like every tool behind the login.
        client = self.client_provider._for_user(upload.subject)
        return client.upload_recipe_image(upload.slug, data, f"photo.{extension}")

    def sse_app(self, mount_path: str | None = None):
        return self._application_lifespan(super().sse_app(mount_path))


def create_server(config: ServerConfig | None = None) -> FastMCP:
    """Build a discoverable server without reading configuration or opening HTTP."""
    server = _MealieServer(config)
    register_prompts(server)
    register_all_tools(server, server.client_provider)
    if config is not None and config.public_url:
        for name in _LOCAL_FILE_TOOLS:
            server.remove_tool(name)
        register_image_upload_tools(server, server.client_provider, server.image_uploads)
    if config is not None:
        server._configure_optional_tools()
    return server


# The SDK's `mcp dev` command discovers this instance without needing credentials.
mcp = create_server()


def main() -> None:
    try:
        config = ServerConfig.from_environment()
        _configure_logging(config.log_level)
        server = create_server(config)
        logger.info({"operation": "Starting Mealie MCP server"})
        server.run(transport=config.transport)
    except Exception as error:
        logger.critical(
            {"operation": "Running Mealie MCP server", "error_type": type(error).__name__}
        )
        raise


if __name__ == "__main__":
    main()
