"""Linking recipe ingredients to foods and units by name."""

import pytest
from mcp.server.fastmcp.exceptions import ToolError

FOODS = [
    {"id": "f-mehl", "name": "Mehl", "pluralName": "", "aliases": []},
    {"id": "f-zwiebel", "name": "Zwiebel", "pluralName": "Zwiebeln", "aliases": []},
    {"id": "f-tomate", "name": "Tomate", "pluralName": None, "aliases": []},
    {"id": "f-salz", "name": "Salz", "aliases": [{"name": "Speisesalz"}]},
    {"id": "f-oel", "name": "Olivenöl", "aliases": []},
    {"id": "f-ei", "name": "Ei", "pluralName": "Eier", "aliases": []},
]
UNITS = [
    {"id": "u-g", "name": "Gramm", "pluralName": "Gramm", "abbreviation": "g"},
    {"id": "u-el", "name": "Esslöffel", "pluralName": "Esslöffel", "abbreviation": "EL"},
    {"id": "u-pfd", "name": "Pfund", "abbreviation": "Pfd.", "pluralAbbreviation": "Pfd."},
]


@pytest.fixture(autouse=True)
def vocabulary(fetcher):
    fetcher.responses["GET", "/api/foods"] = {"items": FOODS}
    fetcher.responses["GET", "/api/units"] = {"items": UNITS}


def _ref(records, record_id):
    return {"id": record_id, "name": next(r["name"] for r in records if r["id"] == record_id)}


def _written(fetcher):
    return fetcher.last("PUT", "/api/recipes/")["json"]["recipeIngredient"]


@pytest.mark.parametrize(
    "text,quantity,unit,food,note",
    [
        ("500 g Mehl", 500, "u-g", "f-mehl", None),
        ("500g Mehl (Type 405)", 500, "u-g", "f-mehl", "Type 405"),
        ("2 Zwiebeln, fein gehackt", 2, None, "f-zwiebel", "fein gehackt"),
        ("1,5 EL Olivenöl", 1.5, "u-el", "f-oel", None),
        ("1 1/2 Pfd. Tomaten", 1.5, "u-pfd", "f-tomate", None),
        ("½ Zwiebel", 0.5, None, "f-zwiebel", None),
        ("2½ EL Olivenöl zum Braten", 2.5, "u-el", "f-oel", "zum Braten"),
        ("Salz nach Geschmack", None, None, "f-salz", "nach Geschmack"),
        ("speisesalz", None, None, "f-salz", None),
        ("3 Eier", 3, None, "f-ei", None),
    ],
)
async def test_known_text_is_linked(invoke, fetcher, text, quantity, unit, food, note):
    result = await invoke("create_recipe", name="Test", ingredients=[text])
    expected = {"food": _ref(FOODS, food)}
    if quantity is not None:
        expected["quantity"] = quantity
    if unit:
        expected["unit"] = _ref(UNITS, unit)
    if note:
        expected["note"] = note
    assert _written(fetcher) == [expected]
    assert "unlinkedIngredients" not in result


@pytest.mark.parametrize(
    "text",
    ["2-3 Zwiebeln", "2 bis 3 Zwiebeln", "Salz und Pfeffer", "1 Prise Magie", "etwas Salz", "1/0 Mehl"],
)
async def test_unclear_text_stays_text_and_is_reported(invoke, fetcher, text):
    result = await invoke("create_recipe", name="Test", ingredients=[text, "500 g Mehl"])
    assert _written(fetcher)[0] == {"note": text}
    assert result["unlinkedIngredients"] == [text]
    assert fetcher.last("POST", "/api/foods") is None


async def test_names_are_linked_and_unknown_ones_created_once(invoke, fetcher):
    result = await invoke(
        "create_recipe",
        name="Test",
        ingredients=[
            {"quantity": 2, "unit": "EL", "food": "olivenöl", "note": "nativ"},
            {"quantity": 1, "unit": "Handvoll", "food": "Bärlauch"},
            {"quantity": 2, "unit": "Handvoll", "food": "bärlauch", "title": "Deko"},
        ],
    )
    generated = "generated-0001"
    assert _written(fetcher) == [
        {"quantity": 2, "unit": _ref(UNITS, "u-el"), "food": _ref(FOODS, "f-oel"), "note": "nativ"},
        {
            "quantity": 1,
            "unit": {"id": generated, "name": "Handvoll"},
            "food": {"id": generated, "name": "Bärlauch"},
        },
        {
            "quantity": 2,
            "unit": {"id": generated, "name": "Handvoll"},
            "food": {"id": generated, "name": "Bärlauch"},
            "title": "Deko",
        },
    ]
    assert "unlinkedIngredients" not in result
    created = [(r["url"], r["json"]) for r in fetcher.requests
               if r["method"] == "POST" and r["url"] != "/api/recipes"]
    assert created == [("/api/foods", {"name": "Bärlauch"}), ("/api/units", {"name": "Handvoll"})]


async def test_ids_need_no_lookup(invoke, fetcher):
    await invoke(
        "update_recipe",
        slug="test-recipe",
        ingredients=[{"quantity": 1, "food": {"id": "f-ei", "name": "Ei"}}],
    )
    assert fetcher.last("GET", "/api/foods") is None
    assert fetcher.last("GET", "/api/units") is None


async def test_update_links_too(invoke, fetcher):
    await invoke("update_recipe", slug="test-recipe", ingredients=[{"quantity": 1, "food": "Eier"}])
    assert _written(fetcher) == [{"quantity": 1, "food": _ref(FOODS, "f-ei")}]


async def test_lookup_failure_creates_no_recipe(invoke, fetcher):
    fetcher.fail_on("/api/foods", 500)
    with pytest.raises(ToolError, match="HTTP 500"):
        await invoke("create_recipe", name="Test", ingredients=["500 g Mehl"])
    assert fetcher.last("POST") is None


@pytest.mark.parametrize("field", ["food", "unit"])
async def test_blank_names_are_rejected(invoke, fetcher, field):
    with pytest.raises(ToolError, match="cannot be empty"):
        await invoke("create_recipe", name="T", ingredients=[{"food": "Mehl", field: " "}])
    assert fetcher.last("POST") is None
