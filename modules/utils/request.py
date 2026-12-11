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
    """Extract client IP address, handling proxies and load balancers."""
    # Check CF-Connecting-IP header (Cloudflare proxy)
    cf_connecting_ip = request.headers.get("CF-Connecting-IP")
    if cf_connecting_ip:
        return cf_connecting_ip.strip()

    # Check X-Forwarded-For header (common with proxies/load balancers)
    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        # X-Forwarded-For can contain multiple IPs, take the first one (original client)
        return forwarded_for.split(",")[0].strip()

    # Check X-Real-IP header (nginx proxy)
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()

    # Fall back to client.host (direct connection)
    if request.client:
        return request.client.host

    return "unknown"


def get_user_agent(request: Request) -> str:
    """Extract user agent string from request headers."""
    return request.headers.get("User-Agent", "unknown")


def get_browser_id(request: Request) -> str:
    """Extract browser ID from request headers."""
    return request.headers.get("X-Browser-Id", "unknown")
