from typing import Any, Dict

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import ToolAnnotations

from image_upload import KEY_HEADER, MAX_IMAGE_BYTES, VALID_MINUTES, ImageUploads

from .errors import tool_error_boundary


def register_image_upload_tools(mcp, mealie, uploads: ImageUploads) -> None:
    """Register the tool that hands out upload keys; it needs the login."""

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Prepare a recipe photo upload", readOnlyHint=False, destructiveHint=False
        )
    )
    def prepare_recipe_image_upload(slug: str) -> Dict[str, Any]:
        """Prepare sending a photo the user attached to the chat, as a recipe's image.

        Attached files never reach this server as tool arguments. Send the file yourself
        from your code execution environment, where attachments are stored (usually
        under /mnt/user-data/uploads):

        1. If has_image is true, ask the user before replacing the current image.
        2. The file must be JPEG, PNG or WebP and at most 4 MB. Convert or shrink it
           first if it is not.
        3. Run upload_command with the quoted file path in place of PHOTO. A JSON reply with
           "success": true means the photo is now the recipe's image.

        If sending fails, for instance because your environment cannot reach the
        server, tell the user that it did not work and that they can add the photo in
        Mealie under Edit, then Image. Do not show upload_command to the user: its key
        works once and expires after 15 minutes.

        Args:
            slug: The unique text identifier for the recipe.

        Returns:
            Dict[str, Any]: recipe (its name), has_image, upload_command with a
                single-use key, max_bytes, and valid_minutes.
        """
        with tool_error_boundary("Error preparing an image upload"):
            access = get_access_token()
            if access is None or not access.subject:
                raise ValueError("Photo uploads need a logged-in user")
            recipe = mealie.get_recipe(slug)
            key = uploads.create(recipe["slug"], access.subject)
            return {
                "recipe": recipe["name"],
                "has_image": bool(recipe.get("image")),
                "upload_command": (
                    f"curl -sS --fail-with-body -T PHOTO -H '{KEY_HEADER}: {key}' "
                    f"'{uploads.upload_url}'"
                ),
                "max_bytes": MAX_IMAGE_BYTES,
                "valid_minutes": VALID_MINUTES,
            }
