"""JWT check: RS256, the issuer's PUBLIC key, exp + iat required, audience / nbf not checked.
The private key never belongs on this server.

The user is the token's `sub`; tokens of the Cherry Credits backend have no `sub` but `user_id`
(then `username`) - those are used instead (30 Nov 2026). The user's analysis is stored under it.
A public key that cannot be read answers 401 with a clear message (was a 500).
"""

from __future__ import annotations

from functools import lru_cache
from typing import Optional

import logging

import jwt
from fastapi import Request

from app import settings
from app.service import user_key


class AuthError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@lru_cache(maxsize=1)
def _public_key() -> bytes:
    try:
        with open(settings.JWT_PUBLIC_KEY_PATH, "rb") as fh:
            return fh.read()
    except OSError:
        raise AuthError("Server is not set up for login (JWT public key missing)") from None


SUBJECT_CLAIMS = ("sub", "user_id", "username")


def subject_from_token(token: str) -> str:
    try:
        payload = jwt.decode(token, _public_key(), algorithms=settings.JWT_ALGORITHMS,
                             options={"verify_signature": True, "verify_exp": True, "verify_iat": True,
                                      "verify_nbf": False, "verify_aud": False, "require": ["exp", "iat"]})
    except jwt.ExpiredSignatureError:
        raise AuthError("Token has expired") from None
    except jwt.InvalidKeyError as exc:                     # the key file is not a usable public key
        logging.getLogger("draw_analyzer").error("JWT public key %s cannot be used: %s",
                                                 settings.JWT_PUBLIC_KEY_PATH, exc)
        raise AuthError("Server login is not set up correctly (JWT public key cannot be used)") from None
    except jwt.InvalidTokenError as exc:
        raise AuthError(f"Invalid token: {exc}") from None
    except (ValueError, TypeError, AttributeError) as exc:  # e.g. a private key or a certificate in the key file
        logging.getLogger("draw_analyzer").error("JWT check failed with key %s: %s", settings.JWT_PUBLIC_KEY_PATH, exc)
        raise AuthError("Server login is not set up correctly (JWT public key cannot be used)") from None
    for claim in SUBJECT_CLAIMS:
        value = payload.get(claim)
        if value not in (None, ""):
            return f"{claim}:{value}" if claim != "sub" else str(value)
    raise AuthError("Invalid token: no user in it (sub / user_id / username)")


def _token(request: Request) -> Optional[str]:
    header = request.headers.get("authorization") or ""
    if header:
        if not header.startswith("Bearer ") or not header[7:].strip():
            raise AuthError("Invalid token format. Use Bearer token.")
        return header[7:].strip()
    return request.query_params.get("token") or None  # EventSource (SSE) cannot send headers


async def current_user(request: Request) -> str:
    if settings.AUTH_DISABLED:
        return user_key("local")
    token = _token(request)
    if not token:
        raise AuthError("Authentication credentials were not provided.")
    return user_key(subject_from_token(token))


async def optional_user(request: Request) -> Optional[str]:
    if settings.AUTH_DISABLED:
        return user_key("local")
    try:
        token = _token(request)
        return user_key(subject_from_token(token)) if token else None
    except AuthError:
        return None
