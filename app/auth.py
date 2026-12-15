"""Clerk session token verification and user deletion.

The app sends Clerk's short-lived session token (RS256 JWT). We verify it
against the instance's JWKS, check issuer / expiry / authorized party, and use
`sub` (the Clerk user id) as the caller's user id.

Config (env):
  CLERK_PUBLISHABLE_KEY   pk_live_... - the issuer/JWKS URL is derived from it
  CLERK_ISSUER            optional override, e.g. https://clerk.stepquest.app
  CLERK_SECRET_KEY        sk_live_... - only for deleting users on account deletion
  CLERK_AUTHORIZED_PARTIES optional comma list; checked when the token has `azp`
"""

import asyncio
import base64
import logging
import os

import httpx
import jwt
from jwt import PyJWKClient

log = logging.getLogger("stepquest.auth")


def _issuer_from_publishable_key(pk: str) -> str:
    try:
        encoded = pk.split("_", 2)[2]
        encoded += "=" * (-len(encoded) % 4)
        host = base64.b64decode(encoded).decode().rstrip("$")
        return f"https://{host}"
    except Exception:
        return ""


ISSUER = (os.environ.get("CLERK_ISSUER") or _issuer_from_publishable_key(os.environ.get("CLERK_PUBLISHABLE_KEY", ""))).rstrip("/")
SECRET_KEY = os.environ.get("CLERK_SECRET_KEY", "")
AUTHORIZED_PARTIES = {p.strip() for p in os.environ.get("CLERK_AUTHORIZED_PARTIES", "").split(",") if p.strip()}

_jwks = PyJWKClient(f"{ISSUER}/.well-known/jwks.json", cache_keys=True, lifespan=3600) if ISSUER else None


class AuthError(Exception):
    pass


async def user_id_from_token(token: str) -> str:
    if not _jwks:
        raise AuthError("auth not configured")
    try:
        signing_key = (await asyncio.to_thread(_jwks.get_signing_key_from_jwt, token)).key
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            issuer=ISSUER,
            leeway=10,
            options={"require": ["exp", "iat", "sub", "iss"], "verify_aud": False},
        )
    except jwt.ExpiredSignatureError as e:
        raise AuthError("token expired") from e
    except (jwt.PyJWTError, jwt.PyJWKClientError) as e:
        raise AuthError("invalid token") from e

    azp = claims.get("azp")
    if azp and AUTHORIZED_PARTIES and azp not in AUTHORIZED_PARTIES:
        raise AuthError("unauthorized party")
    if claims.get("sts") == "pending":  # session with unfinished tasks
        raise AuthError("session pending")
    return claims["sub"]


async def delete_clerk_user(user_id: str) -> None:
    """Remove the login itself (App Store account-deletion requirement)."""
    if not SECRET_KEY:
        raise AuthError("CLERK_SECRET_KEY not configured")
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.delete(
            f"https://api.clerk.com/v1/users/{user_id}",
            headers={"Authorization": f"Bearer {SECRET_KEY}"},
        )
    if r.status_code not in (200, 404):
        raise AuthError(f"Clerk user deletion failed ({r.status_code})")
