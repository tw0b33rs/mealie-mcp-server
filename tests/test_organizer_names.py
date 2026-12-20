"""Assigning existing tags and categories to recipes by name."""

import pytest
from mcp.server.fastmcp.exceptions import ToolError

TAGS = [
    {"id": "t-veg", "name": "Vegetarisch", "slug": "vegetarisch", "groupId": "g"},
    {"id": "t-at", "name": "Österreichisch", "slug": "osterreichisch", "groupId": "g"},
]
CATEGORIES = [{"id": "c-main", "name": "Hauptgericht", "slug": "hauptgericht", "groupId": "g"}]


@pytest.fixture(autouse=True)
def organizers(fetcher):
    fetcher.responses["GET", "/api/organizers/tags"] = {"items": TAGS}
    fetcher.responses["GET", "/api/organizers/categories"] = {"items": CATEGORIES}


def _ref(record):
    return {key: record[key] for key in ("id", "name", "slug")}


@pytest.mark.parametrize("name", ["Österreichisch", " österreichisch ", "ÖSTERREICHISCH"])
async def test_create_recipe_resolves_names(invoke, fetcher, name):
    await invoke("create_recipe", name="Test", tags=[name], categories=["hauptgericht"])
    body = fetcher.last("PUT", "/api/recipes/")["json"]
    assert body["tags"] == [_ref(TAGS[1])]
    assert body["recipeCategory"] == [_ref(CATEGORIES[0])]


async def test_update_recipe_mixes_names_and_references(invoke, fetcher):
    await invoke(
        "update_recipe", slug="r", tags=["Vegetarisch", {"id": "t9", "name": "Neu", "slug": "neu"}]
    )
    body = fetcher.last("PATCH", "/api/recipes/r")["json"]
    assert body == {"tags": [_ref(TAGS[0]), {"id": "t9", "name": "Neu", "slug": "neu"}]}


@pytest.mark.parametrize("field", ["tags", "categories"])
async def test_empty_list_clears_without_lookup(invoke, fetcher, field):
    await invoke("update_recipe", slug="r", **{field: []})
    key = {"tags": "tags", "categories": "recipeCategory"}[field]
    assert [(r["method"], r.get("json")) for r in fetcher.requests] == [("PATCH", {key: []})]


@pytest.mark.parametrize(
    "field,existing", [("tags", "Vegetarisch, Österreichisch"), ("categories", "Hauptgericht")]
)
async def test_unknown_name_is_rejected_before_creating(invoke, fetcher, field, existing):
    with pytest.raises(ToolError, match=f"Unknown {field}: Lecker. Existing {field}: {existing}"):
        await invoke("create_recipe", name="Test", **{field: ["Lecker"]})
    assert {r["method"] for r in fetcher.requests} == {"GET"}


async def test_unknown_name_without_any_records(invoke, fetcher):
    fetcher.responses["GET", "/api/organizers/tags"] = {"items": []}
    with pytest.raises(ToolError, match="Existing tags: none"):
        await invoke("create_recipe", name="Test", tags=["Lecker"])
