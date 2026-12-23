"""Remote-control security contract: this app has none of the three surfaces; tests keep it so.

The behavioural checks in `fleet_ratchets.security_contract` need a code path to drive. This
app has no URL-following fetch, no webhook route and no WebSocket route, so each control carries a
reasoned exemption the security ratchet reads, and the tests below fail the moment a surface
appears so an exemption cannot go stale. Contract:
docs/ratchets/safety/security-ratchet.md ("Safe remote control").
"""

# security-contract-exempt: redirect: no URL a request, payload or chat message names is fetched;
#   every outbound call goes to a fixed API host (Telegram, Google Routes) or to the hub base URL
#   the owner sets in config, so there is no redirect target to refuse.
# security-contract-exempt: replay: the app serves no webhook route; Telegram is send-only and the
#   WhatsApp connector is a local process the app reads from, never a signed inbound delivery.
# security-contract-exempt: ticket: the app serves no WebSocket route, so no socket takes a ticket;
#   the admin page uses plain HTTP requests behind the bearer or session sign-in.

from __future__ import annotations

from starlette.routing import Mount, WebSocketRoute

from app.webapp.server import create_app


def _routes(routes: list[object]) -> list[object]:
    """Every route of the app, descending into mounted sub-apps."""
    flat: list[object] = []
    for route in routes:
        flat.append(route)
        if isinstance(route, Mount):
            flat.extend(_routes(list(route.routes)))
    return flat


def test_the_app_serves_no_websocket_route() -> None:
    sockets = [r for r in _routes(list(create_app().routes)) if isinstance(r, WebSocketRoute)]
    assert not sockets, "a socket route needs assert_ticket_single_use, not an exemption"


def test_the_app_serves_no_webhook_route() -> None:
    paths = [str(getattr(r, "path", "")) for r in _routes(list(create_app().routes))]
    hooks = [p for p in paths if "webhook" in p.lower()]
    assert not hooks, "a webhook route needs a ReplayGuard and assert_replayed_delivery_refused"
