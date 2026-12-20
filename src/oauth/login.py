"""Checks a username and password against the Mealie instance."""

import logging
from dataclasses import dataclass
from typing import Literal

import httpx

logger = logging.getLogger("mealie-mcp")

LoginFailure = Literal["invalid", "locked", "other_household", "unavailable"]


@dataclass(frozen=True)
class LoginResult:
    username: str | None = None
    failure: LoginFailure | None = None


class MealieLogin:
    """Accepts users of the household the server's own API key belongs to.

    The tools act with that API key, so a member of another household must not be
    able to reach this household's data through them.
    """

    def __init__(
        self, base_url: str, api_key: str, transport: httpx.AsyncBaseTransport | None = None
    ):
        self._base_url = base_url
        self._api_key = api_key
        self._transport = transport

    async def authenticate(self, username: str, password: str) -> LoginResult:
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
                user = await self._self(client, response.json()["access_token"])
                service = await self._self(client, self._api_key)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            logger.error({"operation": "Checking login", "error_type": type(error).__name__})
            return LoginResult(failure="unavailable")
        if not user.get("householdId") or user["householdId"] != service.get("householdId"):
            return LoginResult(failure="other_household")
        return LoginResult(username=user["username"])

    @staticmethod
    async def _self(client: httpx.AsyncClient, token: str) -> dict:
        # Cookies from the login must not decide whose identity this returns.
        client.cookies.clear()
        response = await client.get(
            "/api/users/self", headers={"Authorization": f"Bearer {token}"}
        )
        response.raise_for_status()
        return response.json()
