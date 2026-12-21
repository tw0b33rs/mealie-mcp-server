"""Single-use keys with which a chat client sends a photo for a recipe.

Chat clients show an attached photo to the model but do not pass the file on to tools.
Claude can still send it from its code sandbox, where attachments are stored, to
<MCP_PUBLIC_URL>/upload with a key that this server hands out: one key per photo, valid
for a short time and bound to the recipe and to the user who asked for it. The key
travels in a header, so that access logs, which record paths, never contain it.
"""

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import Receive, Scope, Send

from mealie.client import MealieApiError

logger = logging.getLogger("mealie-mcp")

VALID_MINUTES = 15
KEY_HEADER = "Upload-Key"
# The reverse proxy in front of the server takes no larger request bodies.
MAX_IMAGE_BYTES = 4 * 1024 * 1024
_MAX_OPEN = 100


def image_extension(data: bytes) -> str | None:
    """The file type according to the content, which is all Mealie goes by."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


@dataclass(frozen=True)
class PendingUpload:
    slug: str
    subject: str
    expires_at: float


class ImageUploads:
    """Open keys, kept in memory: after a restart the client asks for a new one."""

    def __init__(self, public_url: str):
        self.upload_url = f"{public_url}/upload"
        self._open: dict[str, PendingUpload] = {}

    def create(self, slug: str, subject: str) -> str:
        now = time.monotonic()
        self._open = {key: item for key, item in self._open.items() if item.expires_at > now}
        while len(self._open) >= _MAX_OPEN:
            del self._open[next(iter(self._open))]
        key = secrets.token_urlsafe(32)
        self._open[key] = PendingUpload(slug, subject, now + VALID_MINUTES * 60)
        return key

    def find(self, key: str) -> PendingUpload | None:
        item = self._open.get(key) if key else None
        return item if item and item.expires_at > time.monotonic() else None

    def claim(self, key: str) -> PendingUpload | None:
        """Take the key, so that two requests cannot both use it."""
        item = self.find(key)
        self._open.pop(key, None)
        return item

    def give_back(self, key: str, item: PendingUpload) -> None:
        self._open[key] = item


SavePhoto = Callable[[PendingUpload, bytes, str], Any]


def _error(status: int, message: str) -> Response:
    return JSONResponse({"success": False, "error": message}, status)


def _unknown() -> Response:
    return _error(
        404,
        "This upload key is unknown, used or expired. "
        "Call prepare_recipe_image_upload again for a new one.",
    )


def _reconnect() -> Response:
    return _error(401, "Mealie no longer accepts this login. The user must reconnect.")


class _UploadEndpoint:
    """Refuses unknown keys and oversized photos before reading the body."""

    def __init__(self, uploads: ImageUploads, save: SavePhoto):
        self._uploads = uploads
        self._save_photo = save
        self._receive = RequestBodyLimitMiddleware(request_response(self._save), MAX_IMAGE_BYTES)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        length = request.headers.get("content-length", "")
        if self._uploads.find(request.headers.get(KEY_HEADER, "")) is None:
            response = _unknown()
        elif length.isdigit() and int(length) > MAX_IMAGE_BYTES:
            response = _error(413, "The photo is larger than 4 MB. Shrink it and send it again.")
        else:
            return await self._receive(scope, receive, send)
        await response(scope, receive, send)

    async def _save(self, request: Request) -> Response:
        key = request.headers.get(KEY_HEADER, "")
        data = await request.body()
        item = self._uploads.claim(key)
        if item is None:
            return _unknown()
        extension = image_extension(data)
        if extension is None:
            self._uploads.give_back(key, item)
            return _error(415, "Send the photo itself as JPEG, PNG or WebP.")
        try:
            await run_in_threadpool(self._save_photo, item, data, extension)
        except ToolError:
            # The user's Mealie token is gone; the key is of no use any more.
            return _reconnect()
        # A new client for the user checks Mealie first and lets httpx errors through.
        except (MealieApiError, TimeoutError, ConnectionError, httpx.HTTPError) as error:
            if isinstance(error, MealieApiError) and error.status_code in (401, 403):
                # Deleted in Mealie while the server still held a client for it.
                return _reconnect()
            logger.warning(
                {"operation": "Saving an uploaded photo", "error_type": type(error).__name__}
            )
            self._uploads.give_back(key, item)
            return _error(502, "Mealie could not save the photo. Try once more.")
        logger.info({"operation": "Saved an uploaded photo"})
        return JSONResponse({"success": True, "message": "The photo is now the recipe's image."})


def image_upload_routes(uploads: ImageUploads, save: SavePhoto) -> list[Route]:
    return [Route("/upload", _UploadEndpoint(uploads, save), methods=["PUT"])]
