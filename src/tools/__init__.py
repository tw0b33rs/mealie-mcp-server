from mcp.types import ToolAnnotations

from .ai_import_tools import register_ai_import_tools
from .bring_tools import register_bring_tools
from .categories_tools import register_categories_tools
from .foods_tools import register_foods_tools
from .image_upload_tools import register_image_upload_tools
from .mealplan_tools import register_mealplan_tools
from .parser_tools import register_parser_tools
from .recipe_tools import register_recipe_tools
from .shopping_list_tools import register_shopping_list_tools
from .tags_tools import register_tags_tools
from .tools_tools import register_tools_tools
from .units_tools import register_units_tools


def register_all_tools(mcp, mealie, *, enable_ai_import: bool = False):
    """Register all tools with the MCP server."""
    register_recipe_tools(mcp, mealie)
    register_categories_tools(mcp, mealie)
    register_tags_tools(mcp, mealie)
    register_foods_tools(mcp, mealie)
    register_units_tools(mcp, mealie)
    register_tools_tools(mcp, mealie)
    register_shopping_list_tools(mcp, mealie)
    register_mealplan_tools(mcp, mealie)
    register_parser_tools(mcp, mealie)
    register_bring_tools(mcp, mealie)
    if enable_ai_import:
        register_ai_import_tools(mcp, mealie)
    _annotate_tools(mcp)


def _annotate_tools(mcp) -> None:
    """Mark read-only tools, so clients need not ask for confirmation on each read."""
    for tool in mcp._tool_manager.list_tools():
        read_only = tool.name.startswith("get_") or tool.name == "parse_ingredients"
        tool.annotations = tool.annotations or ToolAnnotations(
            readOnlyHint=read_only,
            destructiveHint=tool.name.startswith(("delete_", "remove_", "update_", "set_")),
            openWorldHint=tool.name.endswith("_from_url") or tool.name == "send_to_bring",
        )


__all__ = [
    "register_ai_import_tools",
    "register_all_tools",
    "register_bring_tools",
    "register_recipe_tools",
    "register_categories_tools",
    "register_tags_tools",
    "register_foods_tools",
    "register_image_upload_tools",
    "register_units_tools",
    "register_tools_tools",
    "register_shopping_list_tools",
    "register_mealplan_tools",
    "register_parser_tools",
]
