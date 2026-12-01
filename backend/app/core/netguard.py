"""Outgoing requests to URLs that clients choose (agent HTTP tools, knowledge-base web pages) must
only reach the public internet, never this server or its network. The VPS also runs other apps on
localhost (GoldCRM), so a URL like http://127.0.0.1:3001/... must not work.

Not airtight against DNS rebinding (the name is resolved here and again by httpx), which is
acceptable for this threat: authenticated clients, not anonymous users.
"""

import asyncio
import ipaddress
import os
from urllib.parse import urlsplit

# Local development: let tools call services on this machine or the LAN.
ALLOW_PRIVATE_URLS = os.getenv("ALLOW_PRIVATE_TOOL_URLS", "").lower() in ("1", "true", "yes")

# The built-in demo tool lives on this server (see app.api.testing).
_DEMO_PATH = "/api/demo/"


class UnsafeUrl(ValueError):
    pass


def _blocked(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast


async def check_public_url(url: str, *, allow_demo: bool = False) -> None:
    """Raise UnsafeUrl unless the URL is http(s) and its host resolves only to public addresses."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UnsafeUrl("Only http and https URLs are allowed.")
    if ALLOW_PRIVATE_URLS:
        return
    host = parts.hostname
    if allow_demo and host in ("localhost", "127.0.0.1") and parts.path.startswith(_DEMO_PATH):
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError as e:
        raise UnsafeUrl(f"Can't find the server {host}.") from e
    if not infos or any(_blocked(info[4][0]) for info in infos):
        raise UnsafeUrl(f"{host} is a private or local address. Use a public URL.")
