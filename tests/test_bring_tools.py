"""Handing ingredients to Bring! through Mealie's shopping list."""

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

LIST = {"id": "list-1", "name": "Bring!"}
LIST_URL = "/api/households/shopping/lists/list-1"
ITEMS = [{"display": "1 kg Mehl"}, {"display": "4 Zwiebeln"}]


@pytest.fixture
def bring(fetcher, monkeypatch):
    """A connected Bring! service; `moved` controls whether it empties the list."""
    state = {"calls": [], "status": 200, "moved": True}

    def respond(request):
        state["calls"].append((request.method, str(request.url)))
        return httpx.Response(state["status"])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "tools.bring_tools.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    monkeypatch.setattr("tools.bring_tools._POLL_SECONDS", 0)
    monkeypatch.setenv("BRING_API_URL", "http://bring.invalid/")
    fetcher.recipe.update(
        recipeServings=4,
        recipeIngredient=[
            {"food": {"name": "Mehl", "householdsWithIngredientFood": []}},
            {"food": {"name": "Salz", "householdsWithIngredientFood": ["family"]}},
            {"food": {"name": "Öl", "householdsWithIngredientFood": ["other"]}},
            {"note": "Text"},
        ],
    )
    fetcher.responses["GET", "/api/users/self"] = {"householdSlug": "family"}
    fetcher.responses["GET", "/api/households/shopping/lists"] = {"items": [LIST]}
    fetcher.responses["POST", f"{LIST_URL}/recipe"] = {**LIST, "listItems": ITEMS}
    handle = fetcher._handle_request

    def handle_request(method, url, **kwargs):
        if (method, url) == ("GET", LIST_URL):
            return {**LIST, "listItems": [] if state["moved"] else ITEMS}
        return handle(method, url, **kwargs)

    fetcher._handle_request = handle_request
    return state


async def test_recipes_are_scaled_and_confirmed(invoke, fetcher, bring):
    result = await invoke(
        "send_to_bring", recipes=[{"slug": "test-recipe", "servings": 6}, {"slug": "test-recipe"}]
    )
    recipe_id = fetcher.recipe["id"]
    assert fetcher.last("POST")["json"] == [
        {"recipeId": recipe_id, "recipeIncrementQuantity": 1.5},
        {"recipeId": recipe_id, "recipeIncrementQuantity": 1},
    ]
    assert bring["calls"] == [("POST", "http://bring.invalid/move-ingredients-from-shopping-list")]
    assert result == {
        "recipes": ["Test Recipe", "Test Recipe"],
        "skippedOnHand": ["Salz"],
        "sentToBring": ["1 kg Mehl", "4 Zwiebeln"],
    }


async def test_meal_plan_range_takes_planned_recipes(invoke, fetcher, bring):
    fetcher.responses["GET", "/api/households/mealplans"] = {
        "items": [{"recipe": {"slug": "test-recipe"}}, {"title": "Essen gehen", "recipe": None}]
    }
    result = await invoke("send_to_bring", start_date="2026-12-21")
    params = fetcher.last("GET", "/api/households/mealplans")["params"]
    assert (params["start_date"], params["end_date"]) == ("2026-12-21", "2026-12-27")
    assert result["recipes"] == ["Test Recipe"]


async def test_list_is_created_when_missing(invoke, fetcher, bring):
    fetcher.responses["GET", "/api/households/shopping/lists"] = {
        "items": [{"id": "x", "name": "Andere"}]
    }
    fetcher.responses["POST", "/api/households/shopping/lists"] = LIST
    await invoke("send_to_bring", recipes=[{"slug": "test-recipe"}])
    assert fetcher.last("POST", "/recipe")["url"] == f"{LIST_URL}/recipe"


async def test_only_on_hand_foods_contact_nobody(invoke, fetcher, bring):
    fetcher.responses["POST", f"{LIST_URL}/recipe"] = {**LIST, "listItems": []}
    result = await invoke("send_to_bring", recipes=[{"slug": "test-recipe"}])
    assert "Nothing to buy" in result["message"]
    assert bring["calls"] == []


async def test_missing_confirmation_is_an_error(invoke, bring):
    bring["moved"] = False
    with pytest.raises(ToolError, match="did not confirm"):
        await invoke("send_to_bring", recipes=[{"slug": "test-recipe"}])


async def test_bring_service_failure_is_reported(invoke, bring):
    bring["status"] = 400
    with pytest.raises(ToolError, match="Error sending ingredients to Bring!"):
        await invoke("send_to_bring", recipes=[{"slug": "test-recipe"}])


@pytest.mark.parametrize(
    "arguments,message",
    [
        ({}, "No recipes"),
        ({"recipes": []}, "No recipes"),
        ({"end_date": "2026-12-21"}, "needs a start_date"),
        ({"start_date": "morgen"}, "Invalid isoformat"),
        ({"recipes": [{"slug": "test-recipe", "servings": 0}]}, "greater than 0"),
    ],
)
async def test_invalid_requests_change_nothing(invoke, fetcher, bring, arguments, message):
    with pytest.raises(ToolError, match=message):
        await invoke("send_to_bring", **arguments)
    assert fetcher.last("POST") is None
    assert bring["calls"] == []


async def test_scaling_needs_recipe_servings(invoke, fetcher, bring):
    fetcher.recipe["recipeServings"] = 0
    with pytest.raises(ToolError, match="no servings"):
        await invoke("send_to_bring", recipes=[{"slug": "test-recipe", "servings": 2}])
    assert fetcher.last("POST") is None


async def test_unconfigured_server_says_so(invoke, fetcher, monkeypatch):
    monkeypatch.delenv("BRING_API_URL", raising=False)
    with pytest.raises(ToolError, match="not connected to Bring!"):
        await invoke("send_to_bring", recipes=[{"slug": "test-recipe"}])
    assert fetcher.requests == []
