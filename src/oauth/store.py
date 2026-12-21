"""SQLite persistence for OAuth clients, logins in progress, codes and tokens.

Login ids, codes and tokens are stored as SHA-256 hashes only, so a copy of the
database cannot be used to log in. The Mealie API token of each user, which the tools
act with, is encrypted with a key derived from the server's own Mealie API key: a copy
of the database alone does not reach Mealie either.
"""

import base64
import hashlib
import json
import os
import sqlite3
import time
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    client_id TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS logins (
    id_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients ON DELETE CASCADE,
    data TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients ON DELETE CASCADE,
    data TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS grants (
    id INTEGER PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients ON DELETE CASCADE,
    subject TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    grant_id INTEGER NOT NULL REFERENCES grants ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
    scopes TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    rotated_at INTEGER
);
CREATE INDEX IF NOT EXISTS tokens_grant ON tokens (grant_id);
CREATE TABLE IF NOT EXISTS mealie_tokens (
    subject TEXT PRIMARY KEY,
    token TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""

# Anyone may register a client, so registrations that never led to a login are
# dropped after a day and capped in number.
_UNUSED_CLIENT_SECONDS = 24 * 3600
_MAX_UNUSED_CLIENTS = 500


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _cipher(secret: str) -> Fernet:
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"mealie-mcp user tokens"
    ).derive(secret.encode())
    return Fernet(base64.urlsafe_b64encode(key))


class OAuthStore:
    def __init__(self, path: str, secret: str):
        if not secret:
            raise ValueError("The token store needs a secret")
        self._cipher = _cipher(secret)
        if path != ":memory:":
            # Create the file privately before SQLite opens it.
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def purge(self) -> None:
        """Drop expired rows and abandoned client registrations."""
        now = int(time.time())
        for table in ("logins", "codes", "tokens"):
            self._db.execute(f"DELETE FROM {table} WHERE expires_at < ?", (now,))
        self._db.execute("DELETE FROM grants WHERE id NOT IN (SELECT grant_id FROM tokens)")
        unused = (
            "client_id NOT IN (SELECT client_id FROM grants"
            " UNION SELECT client_id FROM logins UNION SELECT client_id FROM codes)"
        )
        self._db.execute(
            f"DELETE FROM clients WHERE {unused} AND created_at < ?",
            (now - _UNUSED_CLIENT_SECONDS,),
        )
        self._db.execute(
            f"DELETE FROM clients WHERE client_id IN (SELECT client_id FROM clients WHERE {unused}"
            " ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?)",
            (_MAX_UNUSED_CLIENTS,),
        )

    # Clients

    def save_client(self, client_id: str, data: str) -> None:
        self._db.execute(
            "INSERT INTO clients VALUES (?, ?, ?)", (client_id, data, int(time.time()))
        )

    def get_client(self, client_id: str) -> str | None:
        row = self._db.execute(
            "SELECT data FROM clients WHERE client_id = ?", (client_id,)
        ).fetchone()
        return row["data"] if row else None

    # Logins in progress

    def save_login(self, login_id: str, client_id: str, data: dict[str, Any], ttl: int) -> None:
        self._db.execute(
            "INSERT INTO logins (id_hash, client_id, data, expires_at) VALUES (?, ?, ?, ?)",
            (hash_secret(login_id), client_id, json.dumps(data), int(time.time()) + ttl),
        )

    def get_login(self, login_id: str) -> tuple[str, dict[str, Any]] | None:
        row = self._db.execute(
            "SELECT client_id, data FROM logins WHERE id_hash = ? AND expires_at >= ?",
            (hash_secret(login_id), int(time.time())),
        ).fetchone()
        return (row["client_id"], json.loads(row["data"])) if row else None

    def count_login_failure(self, login_id: str, limit: int) -> bool:
        """Record a failed password; returns False once the login is used up."""
        key = hash_secret(login_id)
        self._db.execute("UPDATE logins SET failures = failures + 1 WHERE id_hash = ?", (key,))
        used_up = self._db.execute(
            "DELETE FROM logins WHERE id_hash = ? AND failures >= ?", (key, limit)
        )
        return used_up.rowcount == 0

    def take_login(self, login_id: str) -> bool:
        """Consume a login; only one caller can succeed."""
        return (
            self._db.execute(
                "DELETE FROM logins WHERE id_hash = ?", (hash_secret(login_id),)
            ).rowcount
            == 1
        )

    # Authorization codes

    def save_code(self, code: str, client_id: str, data: str, expires_at: int) -> None:
        self._db.execute(
            "INSERT INTO codes VALUES (?, ?, ?, ?)",
            (hash_secret(code), client_id, data, expires_at),
        )

    def get_code(self, code: str, client_id: str) -> str | None:
        row = self._db.execute(
            "SELECT data FROM codes WHERE code_hash = ? AND client_id = ? AND expires_at >= ?",
            (hash_secret(code), client_id, int(time.time())),
        ).fetchone()
        return row["data"] if row else None

    def take_code(self, code: str) -> bool:
        """Consume a code; only one caller can succeed."""
        return (
            self._db.execute(
                "DELETE FROM codes WHERE code_hash = ?", (hash_secret(code),)
            ).rowcount
            == 1
        )

    # Grants and tokens

    def create_grant(self, client_id: str, subject: str) -> int:
        cursor = self._db.execute(
            "INSERT INTO grants (client_id, subject, created_at) VALUES (?, ?, ?)",
            (client_id, subject, int(time.time())),
        )
        return cursor.lastrowid

    def save_token(
        self, token: str, grant_id: int, kind: str, scopes: list[str], expires_at: int
    ) -> None:
        self._db.execute(
            "INSERT INTO tokens (token_hash, grant_id, kind, scopes, expires_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (hash_secret(token), grant_id, kind, " ".join(scopes), expires_at),
        )

    def get_token(self, token: str, kind: str) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT t.*, g.client_id, g.subject FROM tokens t JOIN grants g ON g.id = t.grant_id"
            " WHERE t.token_hash = ? AND t.kind = ? AND t.expires_at >= ?",
            (hash_secret(token), kind, int(time.time())),
        ).fetchone()

    def mark_rotated(self, token: str) -> None:
        self._db.execute(
            "UPDATE tokens SET rotated_at = coalesce(rotated_at, ?) WHERE token_hash = ?",
            (int(time.time()), hash_secret(token)),
        )

    def revoke_grant(self, grant_id: int) -> None:
        self._db.execute("DELETE FROM grants WHERE id = ?", (grant_id,))

    # The Mealie API token each user's tools act with

    def save_mealie_token(self, subject: str, token: str) -> None:
        self._db.execute(
            "INSERT INTO mealie_tokens VALUES (?, ?, ?) ON CONFLICT (subject) DO UPDATE"
            " SET token = excluded.token, updated_at = excluded.updated_at",
            (subject, self._cipher.encrypt(token.encode()).decode(), int(time.time())),
        )

    def has_mealie_token(self, subject: str) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM mealie_tokens WHERE subject = ?", (subject,)
            ).fetchone()
            is not None
        )

    def get_mealie_token(self, subject: str) -> str | None:
        """The user's token, or None when there is none or it was sealed with another key."""
        row = self._db.execute(
            "SELECT token FROM mealie_tokens WHERE subject = ?", (subject,)
        ).fetchone()
        if row is None:
            return None
        try:
            return self._cipher.decrypt(row["token"].encode()).decode()
        except InvalidToken:
            return None

    def forget_user(self, subject: str) -> None:
        """End every login of a user and drop their Mealie token, so they log in again."""
        self._db.execute("DELETE FROM grants WHERE subject = ?", (subject,))
        self._db.execute("DELETE FROM mealie_tokens WHERE subject = ?", (subject,))
