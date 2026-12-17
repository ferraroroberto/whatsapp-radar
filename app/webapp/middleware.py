"""Auth middleware for the admin webapp.

The bearer-token middleware is the single auth choke point for the HTTP surface.
Callers that are genuinely local (the PC itself) bypass the token; every other
caller must present it. "Local" is decided from the peer address *and* the
absence of edge headers, because the tunnel daemon is co-located and forwards to
localhost — so a peer address on its own proves nothing about who is calling.
The WebAuthn ceremony endpoints additionally require Tailscale — they are
refused outright over the public Cloudflare tunnel.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
from collections.abc import Callable, Mapping

from fastapi import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from src.remote_bind import requires_sign_in

logger = logging.getLogger(__name__)

# Loopback addresses bypass the bearer-token gate so local probes keep working
# without carrying the token. The bypass applies only to requests that carry no
# edge headers — a forwarded request also presents a loopback peer, so see the
# trust classification in ``BearerTokenMiddleware.dispatch``.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

AUTH_EXEMPT_PREFIXES = ("/static/", "/healthz")
AUTH_EXEMPT_EXACT = frozenset({"/", "/healthz", "/api/login"})

# Tailscale hands every node an address in the CGNAT range. The passkey
# ceremony endpoints are gated to this range (plus loopback and an optional
# user allowlist) and refused over the public tunnel.
_TAILNET_CGNAT = ipaddress.ip_network("100.64.0.0/10")
# Cloudflare's tunnel adds these headers — their presence means the request came
# in over the public edge, never acceptable for a passkey ceremony.
_CLOUDFLARE_HEADERS = ("cf-ray", "cf-connecting-ip")


def via_cloudflare(headers: Mapping[str, str]) -> bool:
    return any(h in headers for h in _CLOUDFLARE_HEADERS)


def is_pc_itself(request: Request) -> bool:
    """True for a request from this PC: a loopback peer that did not come through the tunnel.

    The tunnel daemon runs here and forwards to localhost, so a loopback peer alone
    proves nothing: a request carrying edge headers is remote whatever address it shows.
    """
    client_host = request.client.host if request.client else ""
    return not requires_sign_in(client_host) and not via_cloudflare(request.headers)


def client_in_tailnet(client_host: str, allowlist: list[str]) -> bool:
    """True when the client IP is loopback, in the tailnet, or allowlisted."""
    try:
        ip = ipaddress.ip_address(client_host)
    except ValueError:
        return False
    if ip.is_loopback or ip in _TAILNET_CGNAT:
        return True
    for entry in allowlist or []:
        try:
            if ip in ipaddress.ip_network(str(entry), strict=False):
                return True
        except ValueError:
            if client_host == str(entry):
                return True
    return False


def passkey_http_gate(request: Request) -> JSONResponse | None:
    """Enforce Tailscale-only access on the passkey ceremony endpoints.

    Returns an error response to short-circuit with, or ``None`` to allow.
    Loopback callers are handled by the middleware before this runs.
    """
    if not request.url.path.startswith("/api/webauthn/"):
        return None
    if via_cloudflare(request.headers):
        return JSONResponse(
            status_code=403,
            content={"detail": "passkey endpoints are not reachable over the public tunnel"},
        )
    cfg = request.app.state.webapp_config
    client_host = request.client.host if request.client else ""
    if not client_in_tailnet(client_host, getattr(cfg, "tailnet_allowlist", [])):
        return JSONResponse(
            status_code=403,
            content={"detail": "passkey endpoints are Tailscale-only"},
        )
    return None


def require_authenticated(request: Request) -> None:
    """Route dependency: refuse unless :class:`BearerTokenMiddleware` let this call in.

    The middleware marks a request it admitted by auth (the PC itself, no token
    configured off the public edge, or a matching token); the exempt paths
    (``/``, ``/static/*``, login) are admitted without that mark. A route that
    must never be reachable on an exempt path, such as the restart, depends on
    this so it cannot be mounted open, and an app built without the middleware
    refuses it too.
    """
    if not getattr(request.state, "auth_passed", False):
        raise HTTPException(status_code=401, detail="missing or invalid bearer token")


class BearerTokenMiddleware(BaseHTTPMiddleware):
    """Require Authorization: Bearer <token> on API endpoints (non-loopback only)."""

    def __init__(self, app: ASGIApp, get_token: Callable[[], str]) -> None:
        super().__init__(app)
        self._get_token = get_token

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # See is_pc_itself: a loopback peer alone does not prove the caller is local.
        tunnelled = via_cloudflare(request.headers)
        is_loopback = is_pc_itself(request)
        path = request.url.path

        # Passkey ceremonies are Tailscale-only, enforced even when no bearer
        # token is configured. The PC itself (loopback) is trusted and skips it.
        if not is_loopback:
            gate_err = passkey_http_gate(request)
            if gate_err is not None:
                return gate_err

        if is_loopback:
            request.state.auth_passed = True
            return await call_next(request)

        if path in AUTH_EXEMPT_EXACT or any(
            path.startswith(p) for p in AUTH_EXEMPT_PREFIXES
        ):
            return await call_next(request)

        token = (self._get_token() or "").strip()
        if not token:
            # Nothing is provisioned for a remote caller to present. A request
            # off the public edge must fail closed rather than inherit the
            # unconfigured-token pass-through meant for trusted local networks.
            if tunnelled:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "remote access requires a configured token"},
                )
            request.state.auth_passed = True
            return await call_next(request)

        presented = ""
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            presented = auth_header[7:].strip()
        if not presented:
            presented = request.query_params.get("token", "").strip()

        if presented and hmac.compare_digest(presented.encode("utf-8"), token.encode("utf-8")):
            request.state.auth_passed = True
            return await call_next(request)

        return JSONResponse(
            status_code=401,
            content={"detail": "missing or invalid bearer token"},
            headers={"WWW-Authenticate": 'Bearer realm="whatsapp-radar"'},
        )
