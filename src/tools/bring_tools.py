import os
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

import anyio
import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from mealie import MealieFetcher
from tools.errors import tool_error_boundary

_POLL_SECONDS = 1.0
_MAX_POLLS = 30


class BringRecipe(BaseModel):
    """A recipe to shop for."""

    slug: str = Field(description="Recipe slug, from get_recipes or get_recipe.")
    servings: Optional[float] = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description="Servings to shop for. Defaults to the recipe's own servings.",
    )


def _bring_list_id(mealie: MealieFetcher) -> str:
    """Return the Mealie list that mealie-bring-api empties, creating it if needed."""
    name = os.getenv("MEALIE_BRING_LIST", "Bring!")
    for shopping_list in mealie.get_shopping_lists(per_page=-1)["items"]:
        if shopping_list["name"] == name:
            return shopping_list["id"]
    return mealie.create_shopping_list(name)["id"]


def _scale(recipe: Dict[str, Any], servings: Optional[float]) -> float:
    if servings is None:
        return 1
    base = recipe.get("recipeServings")
    if not base:
        raise ValueError(
            f"Recipe '{recipe['slug']}' has no servings to scale from; set them with "
            "update_recipe or leave out servings"
        )
    return servings / base


def _on_hand(recipe: Dict[str, Any], household: str) -> List[str]:
    return [
        food["name"]
        for ingredient in recipe.get("recipeIngredient") or []
        if (food := ingredient.get("food"))
        and household in (food.get("householdsWithIngredientFood") or [])
    ]


def _describe(item: Dict[str, Any]) -> str:
    return item.get("display") or item.get("note") or ""


def register_bring_tools(mcp: FastMCP, mealie: MealieFetcher) -> None:
    """Register the tool that hands ingredients to the Bring! shopping list app."""

    @mcp.tool()
    async def send_to_bring(
        recipes: Optional[List[BringRecipe]] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Put the ingredients of recipes or of the meal plan on the Bring! shopping list.

        Use this whenever the user wants to shop for something; Bring! is their
        shopping list. Pass recipes, or a date range to take every planned recipe
        in it, or both. Equal ingredients are added up. Foods marked as on hand
        (salt, oil, ...) are skipped. Calling it twice adds everything twice, so
        do not repeat it after a success.

        Args:
            recipes: Recipes to shop for, each with an optional number of servings.
            start_date: First day of the meal plan to shop for (YYYY-MM-DD).
            end_date: Last day, inclusive. Defaults to six days after start_date.

        Returns:
            Dict[str, Any]: The recipes, the items sent to Bring! and the foods
            skipped because they are on hand.
        """
        with tool_error_boundary("Error sending ingredients to Bring!"):
            bring_api_url = os.getenv("BRING_API_URL", "").rstrip("/")
            if not bring_api_url:
                raise ValueError("This server is not connected to Bring! (BRING_API_URL)")
            wanted = [(recipe.slug, recipe.servings) for recipe in recipes or []]
            if end_date and not start_date:
                raise ValueError("end_date needs a start_date")
            if start_date:
                end = end_date or str(date.fromisoformat(start_date) + timedelta(days=6))
                plan = mealie.get_mealplans(start_date=start_date, end_date=end, per_page=-1)
                wanted += [(entry["recipe"]["slug"], None) for entry in plan["items"]
                           if entry.get("recipe")]
            if not wanted:
                raise ValueError(
                    "No recipes to shop for: pass recipes, or a date range with planned recipes"
                )

            household = mealie.get_current_user()["householdSlug"]
            details = {slug: mealie.get_recipe(slug) for slug, _ in wanted}
            additions = [
                {
                    "recipeId": details[slug]["id"],
                    "recipeIncrementQuantity": _scale(details[slug], servings),
                }
                for slug, servings in wanted
            ]
            result = {
                "recipes": [details[slug]["name"] for slug, _ in wanted],
                "skippedOnHand": sorted(
                    {name for recipe in details.values() for name in _on_hand(recipe, household)}
                ),
            }
            list_id = _bring_list_id(mealie)
            updated = mealie.add_recipes_to_shopping_list(list_id, additions)
            result["sentToBring"] = [_describe(item) for item in updated["listItems"]]
            if not result["sentToBring"]:
                return {**result, "message": "Nothing to buy: all ingredients are on hand."}

            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(f"{bring_api_url}/move-ingredients-from-shopping-list")
                response.raise_for_status()
            # mealie-bring-api answers before it has talked to Bring!. It empties the
            # Mealie list only after Bring! accepted the items, so wait for that.
            for _ in range(_MAX_POLLS):
                await anyio.sleep(_POLL_SECONDS)
                if not mealie.get_shopping_list(list_id)["listItems"]:
                    return result
            raise ToolError(
                "Bring! did not confirm the ingredients. They are still on the Mealie shopping "
                "list and may arrive later. Do not send them again; check Bring! first."
            )
