"""Authenticate identity supplied by the private Caddy/Authelia hop.

The proxy must remove visitor-supplied identity headers, complete forward-auth,
then inject this independent secret and the returned Remote-User. Never put the
secret in browser code. Public device endpoints use their own authentication.
"""

from __future__ import annotations

import hmac
from ipaddress import ip_address
from typing import Iterable

from starlette.requests import Request


class TrustedGatewayAuth:
    def __init__(self, secret: str, *, allowed_users: Iterable[str]) -> None:
        if not isinstance(secret, str) or len(secret) < 32:
            raise ValueError("gateway secret must contain at least 32 characters")
        users = frozenset(allowed_users)
        if not users or any(not isinstance(user, str) or not user.strip() or user != user.strip() for user in users):
            raise ValueError("gateway allowed_users must contain explicit user names")
        self._secret = secret.encode("utf-8")
        self._users = users

    def authorize(self, request: Request) -> str | None:
        try:
            if request.client is None or not ip_address(request.client.host).is_loopback:
                return None
        except ValueError:
            return None
        supplied = request.headers.get("x-tax-gateway-token", "")
        user = request.headers.get("remote-user", "")
        if user not in self._users or not hmac.compare_digest(supplied.encode("utf-8"), self._secret):
            return None
        return user


__all__ = ["TrustedGatewayAuth"]
