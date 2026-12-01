"""Password hashing (PBKDF2-HMAC-SHA256), HS256 JWT, and role-based authorisation - all stdlib."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from typing import Any

from rootlens.enums import Role
from rootlens.errors import AuthenticationError, PermissionDeniedError
from rootlens.models import Principal
from rootlens.runtime import Clock

_ITERATIONS = 310_000


def hash_password(password: str, *, iterations: int = _ITERATIONS) -> str:
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iters, salt_hex, digest_hex = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(digest, bytes.fromhex(digest_hex))
    except (ValueError, TypeError):
        return False


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class JwtCodec:
    def __init__(self, secret: str, clock: Clock, ttl_s: int = 3600) -> None:
        if len(secret) < 32:
            raise ValueError("JWT secret must be at least 32 characters")
        self._key, self._clock, self._ttl = secret.encode(), clock, ttl_s

    def encode(self, subject: str, role: Role) -> str:
        if role == Role.AGENT:
            raise ValueError("the agent role cannot be issued via login tokens")
        now = int(self._clock.now().timestamp())
        header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = _b64(json.dumps({"sub": subject, "role": role.name, "iat": now, "exp": now + self._ttl},
                               separators=(",", ":")).encode())
        sig = _b64(hmac.new(self._key, f"{header}.{body}".encode(), hashlib.sha256).digest())
        return f"{header}.{body}.{sig}"

    def decode(self, token: str) -> Principal:
        try:
            header_b64, body_b64, sig = token.split(".")
            header: dict[str, Any] = json.loads(_unb64(header_b64))
            if header.get("alg") != "HS256":           # rejects alg=none and algorithm confusion
                raise AuthenticationError("unsupported token algorithm")
            expected = _b64(hmac.new(self._key, f"{header_b64}.{body_b64}".encode(), hashlib.sha256).digest())
            if not hmac.compare_digest(expected, sig):
                raise AuthenticationError("bad token signature")
            claims: dict[str, Any] = json.loads(_unb64(body_b64))
            if int(claims["exp"]) <= int(self._clock.now().timestamp()):
                raise AuthenticationError("token expired")
            role = Role.parse(claims["role"])
            if role == Role.AGENT:
                raise AuthenticationError("invalid role in token")
            return Principal(str(claims["sub"]), role)
        except AuthenticationError:
            raise
        except (ValueError, KeyError, TypeError) as exc:
            raise AuthenticationError("malformed token") from exc


@dataclass
class UserRecord:
    username: str
    password_hash: str
    role: Role


class UserDirectory:
    """Minimal in-memory user store; a PostgreSQL-backed one replaces it in the full stack."""

    def __init__(self) -> None:
        self._users: dict[str, UserRecord] = {}
        # Same cost as a real hash, so unknown usernames are not distinguishable by response time.
        self._dummy_hash = hash_password("not-a-real-password")

    def add(self, username: str, password: str, role: Role) -> None:
        if role == Role.AGENT:
            raise ValueError("cannot create a user with the agent role")
        self._users[username] = UserRecord(username, hash_password(password), role)

    def authenticate(self, username: str, password: str) -> Principal:
        user = self._users.get(username)
        stored = user.password_hash if user else self._dummy_hash
        ok = verify_password(password, stored)
        if user is None or not ok:
            raise AuthenticationError("invalid credentials")
        return Principal(user.username, user.role)


def require_role(principal: Principal, minimum: Role) -> None:
    """Humans: role must rank >= minimum. The agent principal never satisfies a human-role check."""
    if principal.is_agent or principal.role < minimum:
        raise PermissionDeniedError(f"role {principal.role.name} is not allowed (needs {minimum.name}+)",
                                    principal=principal.id)
