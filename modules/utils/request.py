import ipaddress

from fastapi import Request


# Widths of the ip_address and user_agent columns on users and messages, in
# characters: VARCHAR(45) and VARCHAR(500).
IP_ADDRESS_MAX = 45
USER_AGENT_MAX = 500


def clip(value: str, width: int) -> str:
    """Cut a header value to fit a VARCHAR(width) column instead of failing the insert.

    Postgres counts characters, not bytes, and Starlette decodes each header
    byte as one character, so slicing the string matches the column's limit.
    """
    return value[:width]


def get_client_ip(request: Request) -> str:
    """Return the client's IP address.

    Behind Caddy, CF-Connecting-IP holds the address Caddy derived: Cloudflare's
    value on requests from a Cloudflare edge, the TCP peer otherwise (see
    compose/prod/Caddyfile). Only a single valid address is accepted from it;
    anything else falls back to the connection's peer. X-Forwarded-For and
    X-Real-IP are never read, since a client can set them to anything.

    The result is IPv4 or IPv6 without a zone, never IPv4-mapped IPv6, so it
    fits the 45-character ip_address columns.
    """
    values = request.headers.getlist("cf-connecting-ip")
    if len(values) == 1:
        try:
            addr = ipaddress.ip_address(values[0].strip(" \t"))
        except ValueError:
            addr = None
        if isinstance(addr, ipaddress.IPv6Address):
            if addr.scope_id:
                addr = None
            elif addr.ipv4_mapped:
                addr = addr.ipv4_mapped
        if addr is not None:
            return str(addr)

    if request.client:
        return request.client.host

    return "unknown"


def get_user_agent(request: Request) -> str:
    """Extract user agent string from request headers."""
    return request.headers.get("User-Agent", "unknown")


def get_browser_id(request: Request) -> str:
    """Extract browser ID from request headers."""
    return request.headers.get("X-Browser-Id", "unknown")
