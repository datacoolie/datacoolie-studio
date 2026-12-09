"""Trust checks for Studio's direct local HTTP listener."""

from __future__ import annotations

import ipaddress
import os
import re

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


DEVELOPMENT_ORIGINS = ("http://127.0.0.1:5173", "http://localhost:5173")
_AUTHORITY = re.compile(r"(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::([0-9]{1,5}))?")
_DEFAULT_PORTS = {"http": 80, "https": 443}
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _normalized_host(host: str) -> str:
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return host.lower()


def _authority(value: str, scheme: str) -> tuple[str, str, int] | None:
    match = _AUTHORITY.fullmatch(value)
    if match is None or scheme not in _DEFAULT_PORTS:
        return None
    host, port_text = match.groups()
    if host.startswith("["):
        try:
            host = str(ipaddress.IPv6Address(host[1:-1]))
        except ValueError:
            return None
    port = int(port_text) if port_text is not None else _DEFAULT_PORTS[scheme]
    if not 1 <= port <= 65535:
        return None
    return scheme, _normalized_host(host), port


def _origin(value: str) -> tuple[str, str, int] | None:
    scheme, _, authority = value.partition("://")
    return _authority(authority, scheme)


_DEVELOPMENT_AUTHORITIES = frozenset(map(_origin, DEVELOPMENT_ORIGINS))


def _trusted_host(host: str, server: tuple[str, int | None] | None, bind_host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
        if address.is_loopback:
            return True
        if address.is_unspecified:
            return False
    except ValueError:
        pass
    return host == bind_host or (server is not None and host == _normalized_host(server[0]))


class LocalHTTPMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.bind_host = _normalized_host(os.environ.get("DATACOOLIE_STUDIO_HOST", "").strip("[]"))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        target = _authority(hosts[0], scope["scheme"]) if len(hosts) == 1 else None
        if target is None or not _trusted_host(target[1], scope.get("server"), self.bind_host):
            response = JSONResponse({"detail": "Untrusted Host"}, status_code=400)
            await response(scope, receive, send)
            return

        if scope["method"] not in _SAFE_METHODS:
            origins = headers.getlist("origin")
            if origins:
                origin = _origin(origins[0]) if len(origins) == 1 else None
                allowed = origin is not None and (origin == target or origin in _DEVELOPMENT_AUTHORITIES)
            else:
                allowed = all(
                    site in {"same-origin", "none"} for site in headers.getlist("sec-fetch-site")
                )
            if not allowed:
                response = JSONResponse({"detail": "Untrusted Origin"}, status_code=403)
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)
