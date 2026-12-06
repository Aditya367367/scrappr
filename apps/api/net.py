"""SSRF guard for user-supplied webhook URLs."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

from django.conf import settings


class UnsafeUrl(ValueError):
    pass


def assert_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" and not (settings.DEBUG and parsed.scheme == "http"):
        raise UnsafeUrl("Webhook URLs must use https.")
    host = parsed.hostname
    if not host:
        raise UnsafeUrl("Invalid URL.")
    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeUrl("Webhook host does not resolve.") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise UnsafeUrl("Webhook URL must point to a public address.")
