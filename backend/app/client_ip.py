from ipaddress import ip_address

from fastapi import Request


def get_client_ip(request: Request) -> str:
    """Return Cloudflare's single client-IP value, or the direct peer address.

    Do not read X-Forwarded-For here: it can contain values supplied by the
    caller before Render appends its proxy hops.
    """
    forwarded_ip = request.headers.get("cf-connecting-ip", "").strip()
    if forwarded_ip:
        try:
            return ip_address(forwarded_ip).compressed
        except ValueError:
            pass

    client = request.client
    return client.host if client else "unknown"
