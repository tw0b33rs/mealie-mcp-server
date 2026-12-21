"""Checks a username and password against the Mealie instance."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import httpx

logger = logging.getLogger("mealie-mcp")

LoginFailure = Literal["invalid", "locked", "other_household", "unavailable"]

# Shown in the user's Mealie profile under API tokens.
TOKEN_NAME = "KI-Chats"


@dataclass(frozen=True)
class LoginResult:
    username: str | None = None
    # The user's own Mealie API token: the tools act with it, so what they create is theirs.
    token: str | None = None
    failure: LoginFailure | None = None


class MealieLogin:
    """Accepts users of the household the server's own API key belongs to.

    A login yields an API token of the user's own, which the tools act with, so Mealie
    names that user as the author. Only members of the server's household are accepted:
    the server's key still serves the parts that run without a login.
    """

    def __init__(
        self, base_url: str, api_key: str, transport: httpx.AsyncBaseTransport | None = None
    ):
        self._base_url = base_url
        self._api_key = api_key
        self._transport = transport

    async def authenticate(
        self,
        username: str,
        password: str,
        known_token: Callable[[str], str | None] = lambda _: None,
    ) -> LoginResult:
        """Check the password and return the user's token, reusing one from earlier logins."""
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url, timeout=15, transport=self._transport
            ) as client:
                response = await client.post(
                    "/api/auth/token", data={"username": username, "password": password}
                )
                if response.status_code == 423:
                    return LoginResult(failure="locked")
                if response.status_code in (400, 401, 422):
                    return LoginResult(failure="invalid")
                response.raise_for_status()
                session = response.json()["access_token"]
                user = await self._self(client, session)
                service = await self._self(client, self._api_key)
                if not user.get("householdId") or user["householdId"] != service.get(
                    "householdId"
                ):
                    return LoginResult(failure="other_household")
                token = known_token(user["username"])
                if not token or not await self._belongs_to(client, token, user["id"]):
                    token = await self._create_token(client, session)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            logger.error({"operation": "Checking login", "error_type": type(error).__name__})
            return LoginResult(failure="unavailable")
        return LoginResult(username=user["username"], token=token)

    @classmethod
    async def _belongs_to(cls, client: httpx.AsyncClient, token: str, user_id: str) -> bool:
        """Whether a stored token still works and still names this user."""
        try:
            return (await cls._self(client, token)).get("id") == user_id
        except httpx.HTTPStatusError as error:
            if error.response.status_code in (401, 403):
                return False
            raise

    @staticmethod
    async def _create_token(client: httpx.AsyncClient, session: str) -> str:
        client.cookies.clear()
        response = await client.post(
            "/api/users/api-tokens",
            json={"name": TOKEN_NAME},
            headers={"Authorization": f"Bearer {session}"},
        )
        response.raise_for_status()
        token = response.json()["token"]
        if not isinstance(token, str) or not token:
            raise ValueError("Mealie returned no API token")
        return token

    @staticmethod
    async def _self(client: httpx.AsyncClient, token: str) -> dict:
        # Cookies from the login must not decide whose identity this returns.
        client.cookies.clear()
        response = await client.get(
            "/api/users/self", headers={"Authorization": f"Bearer {token}"}
        )
        response.raise_for_status()
        return response.json()
