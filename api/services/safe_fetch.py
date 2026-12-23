"""
Fetch a link a merchant typed — a logo, a Wallet picture — without letting it
point the server at itself (security audit 2026-12-21, SSRF: the Wallet picture
fetch opened http://127.0.0.1 in the lab).

Only http(s), only to an address on the public internet: never loopback, a
private network (10/8, 172.16/12, 192.168/16, fc00::/7), link-local (the
cloud's metadata at 169.254.169.254), « this host » (0.0.0.0), multicast or
reserved. Every address the name resolves to is checked, every redirect is
checked again, and at most MAX_BYTES are read.

    fetch(url)       → bytes, or None when refused or failed
    public_url(url)  → True when the link may be opened
"""
from __future__ import annotations

import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

MAX_BYTES = 8 * 1024 * 1024          # a card picture is far smaller
TIMEOUT_S = 4.0
UA = "FidClic-images/1"


def _ip_ok(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    return a.is_global and not (a.is_multicast or a.is_reserved or a.is_loopback or a.is_private
                                or a.is_link_local or a.is_unspecified)


def public_url(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        return False
    host = u.hostname
    try:
        port = u.port or (443 if u.scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (OSError, ValueError, UnicodeError):
        return False
    ips = {i[4][0] for i in infos}
    return bool(ips) and all(_ip_ok(ip) for ip in ips)


class _NoInsideRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(newurl):
            raise urllib.error.HTTPError(newurl, code, "redirect to a refused address", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, timeout: float, max_bytes: int) -> Optional[bytes]:
    opener = urllib.request.build_opener(_NoInsideRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with opener.open(req, timeout=timeout) as r:      # noqa: S310 — checked by public_url
        data = r.read(max_bytes + 1)
    return None if len(data) > max_bytes else data


def fetch(url: str, timeout: float = TIMEOUT_S, max_bytes: int = MAX_BYTES) -> Optional[bytes]:
    if not public_url(url):
        return None
    try:
        return _open(url, timeout, max_bytes)
    except Exception:
        return None
