"""OAuth 2.1 login for the HTTP transport, backed by Mealie user accounts."""

from .login import MealieLogin
from .provider import DEFAULT_REDIRECT_URIS, SCOPE, MealieOAuthProvider
from .routes import auth_settings, oauth_routes
from .store import OAuthStore

__all__ = [
    "DEFAULT_REDIRECT_URIS",
    "SCOPE",
    "MealieLogin",
    "MealieOAuthProvider",
    "OAuthStore",
    "auth_settings",
    "oauth_routes",
]
