"""Resolve one explicitly submitted profile. Never open the redirect target."""
from __future__ import annotations

from concurrent.futures import Future
import http.client
import io
import ipaddress
import re
import socket
import ssl
import threading
import time
from urllib.parse import unquote

import anchor_roster


_HOST = "v.douyin.com"
_TIMEOUT = 5.0
_HEADER_LIMIT = 16 * 1024
_SLOTS = threading.BoundedSemaphore(2)
_SHORT = re.compile(
    r"""(?<![^\s<>"'“”‘’()【】（）《》「」，。！？；、：:\u3400-\u9fff])"""
    r"""https://v\.douyin\.com/[A-Za-z0-9_-]{1,64}/?"""
    r"""(?=$|[\s<>"'“”‘’()【】（）《》「」，。！？；、：\u3400-\u9fff]|[.,;!]+(?:\s|$))"""
)
# Dotted nicknames and copy codes (e.g. J.II) alone are not reliable URLs.
# Reject explicit URLs, even bare Douyin hosts, and other hosts with a route.
_OTHER_LINK = re.compile(
    r"//|(?<![a-z0-9-])(?:ies)?douyin\.com(?![a-z0-9-])"
    r"|(?<![a-z0-9-])[a-z0-9-]{1,63}\.(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})(?=[/?#]|:\d)"
    r"|(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?=[/?#]|:\d)",
    re.ASCII | re.IGNORECASE,
)
_PROFILE = re.compile(r"https://(?:www\.)?(?:ies)?douyin\.com/[A-Za-z0-9_=/\-]+(?:[?#][!-~]*)?")
MESSAGES = {
    "invalid_profile": "请只粘贴一个抖音个人主页分享短链、主页长链接或完整 sec_uid。",
    "share_not_profile": "短链未指向唯一的抖音个人主页，请从主播主页重新分享，或粘贴主页长链接。",
    "share_unavailable": "暂时无法解析抖音分享短链，请稍后重试或粘贴主页长链接。",
}


class ShareProfileError(ValueError):
    def __init__(self, code: str):
        self.code = code
        self.retryable = code == "share_unavailable"
        super().__init__(MESSAGES[code])


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _headers(tls, deadline):
    # Stop at the header terminator. No content decoding, HTML, or cookie jar.
    data = bytearray()
    while b"\r\n\r\n" not in data:
        if len(data) >= _HEADER_LIMIT:
            raise OSError
        tls.settimeout(_remaining(deadline))
        chunk = tls.recv(min(2048, _HEADER_LIMIT - len(data)))
        if not chunk:
            raise OSError
        data.extend(chunk)
    head = data.partition(b"\r\n\r\n")[0]
    status, _, fields = head.partition(b"\r\n")
    match = re.fullmatch(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?", status)
    headers = http.client.parse_headers(io.BytesIO(fields + b"\r\n\r\n"))
    if not match or headers.defects:
        raise OSError
    return int(match[1]), tuple(headers.get_all("Location", ()))


def _exchange(url, deadline):
    # Resolve only the constant host. Pin a public address to this socket so
    # neither a second DNS lookup nor environment proxy settings can redirect it.
    if not _SHORT.fullmatch(url):
        raise ValueError
    targets = {}
    for family, _, _, _, target in socket.getaddrinfo(_HOST, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP):
        ip = ipaddress.ip_address(target[0])
        if (family not in {socket.AF_INET, socket.AF_INET6} or target[1] != 443
                or not ip.is_global or ip.is_multicast or ip.is_reserved):
            continue
        targets.setdefault(family, target)
    if not targets:
        raise OSError
    context = ssl.create_default_context()
    # Keep time for the alternate family on dual-stack hosts. Never retry TLS
    # or a request that could already have reached the platform.
    for index, (family, target) in enumerate(targets.items()):
        budget = _remaining(deadline) / (len(targets) - index)
        try:
            connection = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            continue
        with connection as sock:
            sock.settimeout(budget)
            try:
                sock.connect(target)
            except OSError:
                continue
            sock.settimeout(_remaining(deadline))
            with context.wrap_socket(sock, server_hostname=_HOST) as tls:
                path = url.removeprefix("https://" + _HOST)
                tls.settimeout(_remaining(deadline))
                tls.sendall(f"GET {path} HTTP/1.1\r\nHost: {_HOST}\r\nConnection: close\r\n\r\n".encode("ascii"))
                return _headers(tls, deadline)
    raise OSError


def _request_redirect(url: str, timeout: float) -> tuple[int, tuple[str, ...]]:
    # System DNS can outlive a socket timeout. Bound both caller latency and
    # outstanding workers, and recheck the deadline before connect and send.
    deadline = time.monotonic() + timeout
    result = Future()

    def worker():
        try:
            result.set_result(_exchange(url, deadline))
        except Exception:
            result.set_exception(OSError())
        finally:
            _SLOTS.release()

    if not _SLOTS.acquire(blocking=False):
        raise OSError
    try:
        threading.Thread(target=worker, daemon=True).start()
    except RuntimeError:
        _SLOTS.release()
        raise
    return result.result(timeout=_remaining(deadline))


def resolve_anchor_uid(value: str, *, transport=None) -> str:
    """For explicit adds only. Ordinary long links and IDs stay offline."""
    if not isinstance(value, str) or not 0 < len(value) <= 4096:
        raise ShareProfileError("invalid_profile")
    short = _SHORT.search(value)
    if not short:
        try:
            return anchor_roster.parse_anchor_uid(value)
        except ValueError:
            raise ShareProfileError("invalid_profile") from None
    rest = unquote(value[:short.start()] + " " + value[short.end():])
    if (_OTHER_LINK.search(rest) or anchor_roster.SEC_UID_PREFIX in rest
            or anchor_roster.SEC_UID_PREFIX in short[0]):
        raise ShareProfileError("invalid_profile")
    url = short[0].rstrip("/") + "/"
    try:
        status, locations = (transport or _request_redirect)(url, _TIMEOUT)
    except (OSError, ValueError, RuntimeError, http.client.HTTPException):
        raise ShareProfileError("share_unavailable") from None
    if status not in {301, 302, 303, 307, 308}:
        raise ShareProfileError("share_not_profile" if status in {404, 410} else "share_unavailable")
    if (len(locations) != 1 or not isinstance(locations[0], str)
            or len(locations[0]) > 4096 or not _PROFILE.fullmatch(locations[0])):
        raise ShareProfileError("share_not_profile")
    try:
        # Only the canonical path identifies the account. Check decoded tracking
        # fields for a conflicting identity without sending them anywhere.
        return anchor_roster.parse_anchor_uid(unquote(locations[0]))
    except ValueError:
        raise ShareProfileError("share_not_profile") from None
