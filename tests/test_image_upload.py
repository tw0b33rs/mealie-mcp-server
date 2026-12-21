"""Photos sent from a chat client's sandbox with a single-use key, end to end."""

import json
import re
from types import SimpleNamespace

import httpx
import pytest

import image_upload
import server as server_module
from image_upload import MAX_IMAGE_BYTES, ImageUploads, image_extension
from test_oauth import BASE, FakeMealie, _call, _connect, running_server

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 64
WEBP = b"RIFF\x40\x00\x00\x00WEBPVP8 " + b"w" * 64
UPLOAD = f"{BASE}/upload"


class RecipeMealie(FakeMealie):
    """Adds one recipe, whose image the users can replace."""

    def __init__(self):
        super().__init__()
        self.image: str | None = None
        self.uploads: list[tuple[str, bytes]] = []
        self.failures = 0

    def __call__(self, request):
        path = request.url.path
        if not path.startswith("/api/recipes/"):
            return super().__call__(request)
        if self._identity(request.headers.get("authorization", "")) is None:
            return httpx.Response(401)
        slug = path.removeprefix("/api/recipes/").removesuffix("/image")
        if slug != "tortellini":
            return httpx.Response(404, json={"detail": "Recipe not found"})
        if request.method == "GET":
            return httpx.Response(
                200, json={"id": "r1", "slug": slug, "name": "Tortellini", "image": self.image}
            )
        assert request.method == "PUT" and path.endswith("/image"), (request.method, path)
        if self.failures:
            self.failures -= 1
            return httpx.Response(500)
        self.uploads.append((request.headers["authorization"], request.content))
        self.image = "new"
        return httpx.Response(200, json={"image": "new"})


@pytest.fixture
async def http(monkeypatch, tmp_path):
    async with running_server(monkeypatch, tmp_path, RecipeMealie()) as client:
        yield client


def _prepare_message(slug):
    return {
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "prepare_recipe_image_upload", "arguments": {"slug": slug}},
    }


async def _prepare(http, slug="tortellini"):
    _, tokens = await _connect(http)
    result = (await _call(http, tokens["access_token"], _prepare_message(slug))).json()["result"]
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


async def _key(http):
    command = (await _prepare(http))["upload_command"]
    return re.search(r"-H 'Upload-Key: ([\w-]+)'", command)[1]


async def _put(http, key, content):
    return await http.put(UPLOAD, content=content, headers={"Upload-Key": key})


def _form_field(body, name):
    head = f'name="{name}"'.encode()
    return body.split(head, 1)[1].split(b"\r\n\r\n", 1)[1].split(b"\r\n--", 1)[0]


async def test_an_attached_photo_becomes_the_recipe_image(http):
    prepared = await _prepare(http)
    assert prepared["recipe"] == "Tortellini"
    assert prepared["has_image"] is False
    assert prepared["valid_minutes"] == 15
    command = prepared["upload_command"]
    key = re.fullmatch(
        rf"curl -sS --fail-with-body -T PHOTO -H 'Upload-Key: ([\w-]{{43}})' '{UPLOAD}'", command
    )[1]

    # Claude's sandbox sends the file without any login of its own. The key stays out
    # of the path, which access logs record.
    response = await _put(http, key, JPEG)
    assert response.status_code == 200
    assert response.json()["success"] is True
    # Saved with the token of the user who asked for the address.
    [(authorization, body)] = http.mealie.uploads
    assert authorization == "Bearer key-alice-1"
    assert _form_field(body, "image") == JPEG
    assert _form_field(body, "extension") == b"jpg"
    assert (await _prepare(http))["has_image"] is True


@pytest.mark.parametrize("photo,extension", [(PNG, b"png"), (WEBP, b"webp")])
async def test_png_and_webp_keep_their_type(http, photo, extension):
    assert (await _put(http, await _key(http), photo)).status_code == 200
    [(_, body)] = http.mealie.uploads
    assert _form_field(body, "extension") == extension


async def test_a_key_works_once(http):
    key = await _key(http)
    assert (await _put(http, key, JPEG)).status_code == 200
    response = await _put(http, key, JPEG)
    assert response.status_code == 404
    assert "prepare_recipe_image_upload" in response.json()["error"]
    assert len(http.mealie.uploads) == 1


async def test_missing_unknown_and_expired_keys_are_refused(http, monkeypatch):
    assert (await http.put(UPLOAD, content=JPEG)).status_code == 404
    assert (await _put(http, "", JPEG)).status_code == 404
    assert (await _put(http, "made-up", JPEG)).status_code == 404
    key = await _key(http)
    # The old form with the key in the path does not exist.
    assert (await http.put(f"{UPLOAD}/{key}", content=JPEG)).status_code == 404
    later = image_upload.time.monotonic() + 15 * 60 + 1
    monkeypatch.setattr(image_upload, "time", SimpleNamespace(monotonic=lambda: later))
    assert (await _put(http, key, JPEG)).status_code == 404
    assert http.mealie.uploads == []


async def test_only_photos_are_accepted(http):
    key = await _key(http)
    for content in (b"GIF89a" + b"g" * 64, b"<html></html>", b""):
        response = await _put(http, key, content)
        assert response.status_code == 415
    assert http.mealie.uploads == []
    # A wrong file does not use up the key.
    assert (await _put(http, key, JPEG)).status_code == 200


async def test_oversized_photos_are_refused(http):
    key = await _key(http)
    oversized = JPEG + b"x" * MAX_IMAGE_BYTES
    assert (await _put(http, key, oversized)).status_code == 413

    async def stream():
        # Without a Content-Length the limit applies while reading.
        for _ in range(5):
            yield JPEG + b"x" * (MAX_IMAGE_BYTES // 4)

    assert (await _put(http, key, stream())).status_code == 413
    assert http.mealie.uploads == []
    assert (await _put(http, key, JPEG + b"x" * (MAX_IMAGE_BYTES - 100))).status_code == 200


async def test_a_failed_save_can_be_tried_again(http):
    key = await _key(http)
    http.mealie.failures = 1
    response = await _put(http, key, JPEG)
    assert response.status_code == 502
    assert response.json()["success"] is False
    assert (await _put(http, key, JPEG)).status_code == 200
    assert len(http.mealie.uploads) == 1


async def test_a_lost_mealie_token_ends_the_key(http):
    key = await _key(http)
    http.provider.store._db.execute("DELETE FROM mealie_tokens")
    response = await _put(http, key, JPEG)
    assert response.status_code == 401
    assert "reconnect" in response.json()["error"]
    assert (await _put(http, key, JPEG)).status_code == 404
    assert http.mealie.uploads == []


async def test_a_token_deleted_in_mealie_asks_to_reconnect(http):
    key = await _key(http)
    http.mealie.revoked.add("key-alice-1")
    response = await _put(http, key, JPEG)
    assert response.status_code == 401
    assert http.mealie.uploads == []


async def test_unknown_recipes_get_no_key(http):
    _, tokens = await _connect(http)
    message = _prepare_message("does-not-exist")
    result = (await _call(http, tokens["access_token"], message)).json()["result"]
    assert result["isError"] is True
    assert "Upload-Key" not in result["content"][0]["text"]


async def test_the_tool_needs_the_login():
    config = server_module.ServerConfig("http://mealie.invalid", "placeholder")
    names = {tool.name for tool in await server_module.create_server(config).list_tools()}
    assert "create_recipe" in names
    assert "prepare_recipe_image_upload" not in names


def test_open_keys_are_capped():
    uploads = ImageUploads(BASE)
    first = uploads.create("tortellini", "alice")
    for _ in range(image_upload._MAX_OPEN):
        uploads.create("tortellini", "alice")
    assert uploads.find(first) is None
    assert len(uploads._open) == image_upload._MAX_OPEN


@pytest.mark.parametrize(
    "data,extension",
    [
        (JPEG, "jpg"),
        (PNG, "png"),
        (WEBP, "webp"),
        (b"RIFF\x40\x00\x00\x00WAVEfmt ", None),
        (b"\x00\x00\x00\x18ftypheic", None),
        (b"GIF89a", None),
        (b"", None),
    ],
)
def test_image_extension_goes_by_content(data, extension):
    assert image_extension(data) == extension
