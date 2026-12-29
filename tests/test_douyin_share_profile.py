"""Synthetic shares and in-memory HTTP replies. No network, account or files."""
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
import socket
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import douyin_share_profile as share


UID = "MS4wLjABAAAA" + "x_-a" * 10
OTHER = "MS4wLjABAAAA" + "z" * 40
SHORT = "https://v.douyin.com/SyN_12-t/"
LONG = "https://www.douyin.com/user/" + UID
MOBILE = "https://www.iesdouyin.com/share/user/" + UID + "/?from=share"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    # Even a regression in short-link detection must never touch real DNS/TLS.
    monkeypatch.setattr(share, "socket", SimpleNamespace())
    monkeypatch.setattr(share, "ssl", SimpleNamespace())


@pytest.mark.parametrize("value", [UID, UID + "==?source=fixture", LONG, "查看主页 " + MOBILE])
def test_existing_input_stays_offline(value):
    transport = Mock()
    assert share.resolve_anchor_uid(value, transport=transport) == UID + ("==" if "==" in value else "")
    transport.assert_not_called()


@pytest.mark.parametrize("text", [
    SHORT, "分享主页\n" + SHORT + "，复制后打开抖音。", "主页：“" + SHORT + "”",
    "5.23 复制打开抖音，看看【示例】" + SHORT + " 12/25 AbC:/",
    "看看" + SHORT + "打开抖音", "(" + SHORT + ").", SHORT + "!",
    SHORT.rstrip("/"), "L@W.mD 12/25 " + SHORT.rstrip("/") + ", 打开抖音",
    "3.12 复制打开抖音 " + SHORT + " J.II 12/25",
    "看看【示例 A.BC 课堂】" + SHORT + " 11/19",
    "J.II:/ 12/25 " + SHORT + " 【示例】",
])
def test_extract_only_the_short_url(text):
    transport = Mock(return_value=(302, (MOBILE,)))
    assert share.resolve_anchor_uid(text, transport=transport) == UID
    transport.assert_called_once_with(SHORT, 5.0)


@pytest.mark.parametrize("value", [
    "", None, 1, "a" * 4096 + " " + SHORT, SHORT + " " + SHORT, SHORT + " " + LONG,
    LONG + " " + SHORT, SHORT + " " + UID, OTHER + "，" + SHORT, SHORT + " v.douyin.com/other/",
    SHORT + " J.II/path", SHORT + " 示例.example.invalid/path", SHORT + " other.invalid:443/path",
    SHORT + " 127.0.0.1/index", SHORT + " foo.example?target=1", SHORT + " @user.example/path",
    SHORT + " douyin.com", "【V.DOUYIN.COM】" + SHORT, SHORT + "，www.iesdouyin.com。",
    SHORT + " https://example.invalid", SHORT + " ftp://other.invalid/",
    SHORT + " https%3A%2F%2Fexample.invalid", SHORT + " %4D" + OTHER[1:],
    SHORT + " //example.invalid/", "https://other.invalid/q=" + SHORT, SHORT + "?key=unsafe",
    SHORT + "more/", SHORT + "#ignored", SHORT + ".evil.invalid", SHORT + "@evil.invalid",
    "https://v.douyin.com/" + "x" * 65 + "/", "https://v.douyin.com/../",
    "http://v.douyin.com/share/", "https://v.douyin.com:443/share/",
    "https://user:password@v.douyin.com/share/", "https://v.douyin.com.evil.invalid/share/",
    "https://v.douyin.com/encoded%20token/", "https://v.douyin.com/" + UID + "/",
    "https://live.douyin.com/123", "https://www.douyin.com/video/123",
])
def test_reject_before_transport(value):
    transport = Mock()
    with pytest.raises(share.ShareProfileError) as error:
        share.resolve_anchor_uid(value, transport=transport)
    assert error.value.code == "invalid_profile" and not error.value.retryable
    transport.assert_not_called()


@pytest.mark.parametrize(("status", "target"), [
    (301, LONG), (302, MOBILE), (303, MOBILE.replace("www.", "")),
    (307, LONG.replace("www.", "") + "/?a=1#profile"), (308, LONG + "=="),
])
def test_profile_path_is_the_only_identity_source(status, target):
    transport = Mock(return_value=(status, (target,)))
    assert share.resolve_anchor_uid(SHORT, transport=transport) == UID + ("==" if "==" in target else "")
    transport.assert_called_once()


@pytest.mark.parametrize("locations", [
    (), (LONG, LONG), (SHORT,), ("/user/" + UID,), ("//www.douyin.com/user/" + UID,),
    (LONG.replace("https:", "http:"),), (LONG.replace("www.", "evil."),),
    (LONG.replace(".com/", ".com:443/"),), (LONG.replace(".com/", ".com.evil.invalid/"),),
    (LONG.replace("www.", "a:b@www."),), (LONG + "/video/1",), (LONG + "\r\nLocation: " + LONG,),
    ("https://127.0.0.1/user/" + UID,), ("https://www.douyin.com/share/user/" + UID,),
    ("https://www.iesdouyin.com/user/" + UID,), ("https://live.douyin.com/123?sec_uid=" + UID,),
    ("https://www.douyin.com/video/123?sec_uid=" + UID,), (LONG + "?other=" + OTHER,),
    (LONG + "?other=%4D" + OTHER[1:],), (LONG + "?redirect=https%3A%2F%2Fexample.invalid",),
    (LONG + "?tracking=" + "A" * 4096,), (LONG + "%2F",),
])
def test_reject_untrusted_or_ambiguous_location_without_following(locations):
    transport = Mock(return_value=(302, locations))
    with pytest.raises(share.ShareProfileError) as error:
        share.resolve_anchor_uid(SHORT, transport=transport)
    assert error.value.code == "share_not_profile" and not error.value.retryable
    assert UID not in str(error.value) and SHORT not in str(error.value)
    transport.assert_called_once()


@pytest.mark.parametrize("status", [200, 403, 404, 410, 429, 503])
def test_response_without_redirect_is_never_a_confirmation(status):
    transport = Mock(return_value=(status, (LONG,)))
    with pytest.raises(share.ShareProfileError) as error:
        share.resolve_anchor_uid(SHORT, transport=transport)
    assert error.value.retryable == (status not in {404, 410})
    transport.assert_called_once()


def test_network_failure_is_redacted_and_never_retried_automatically():
    transport = Mock(side_effect=TimeoutError("private details " + SHORT + LONG))
    with pytest.raises(share.ShareProfileError) as error:
        share.resolve_anchor_uid(SHORT, transport=transport)
    assert error.value.retryable and error.value.code == "share_unavailable"
    assert all(value not in repr(error.value) for value in ("private", SHORT, UID))
    transport.assert_called_once()


def fake_connection(address, reply=b""):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    target = (address, 443, 0, 0) if family == socket.AF_INET6 else (address, 443)
    raw, tls = Mock(), Mock()
    tls.recv.side_effect = BytesIO(reply).read
    share.socket = SimpleNamespace(
        AF_INET=socket.AF_INET, AF_INET6=socket.AF_INET6, SOCK_STREAM=socket.SOCK_STREAM,
        IPPROTO_TCP=socket.IPPROTO_TCP, socket=Mock(return_value=nullcontext(raw)),
        getaddrinfo=Mock(return_value=[(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", target)]),
    )
    context = Mock()
    context.wrap_socket.return_value = nullcontext(tls)
    share.ssl.create_default_context = Mock(return_value=context)
    return raw, tls, context


def test_transport_pins_address_preserves_tls_name_and_discards_cookies():
    header = f"HTTP/1.1 302 Found\r\nSet-Cookie: private=yes\r\nLocation: {MOBILE}\r\n\r\n"
    raw, tls, context = fake_connection("93.184.216.34", header.encode())
    assert share.resolve_anchor_uid("不发送的文字 " + SHORT) == UID
    share.socket.getaddrinfo.assert_called_once_with("v.douyin.com", 443, type=socket.SOCK_STREAM,
                                                    proto=socket.IPPROTO_TCP)
    raw.connect.assert_called_once_with(("93.184.216.34", 443))
    context.wrap_socket.assert_called_once_with(raw, server_hostname="v.douyin.com")
    tls.sendall.assert_called_once_with(b"GET /SyN_12-t/ HTTP/1.1\r\nHost: v.douyin.com\r\nConnection: close\r\n\r\n")
    tls.recv.assert_called_once()


@pytest.mark.parametrize("connect_failed", [True, False])
def test_try_another_address_family_only_if_connect_failed(connect_failed):
    reply = f"HTTP/1.1 302 Found\r\nLocation: {MOBILE}\r\n\r\n"
    ipv4, tls, context = fake_connection("93.184.216.34", reply.encode())
    ipv6 = Mock()
    target = ("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0)
    share.socket.getaddrinfo.return_value.insert(0, (socket.AF_INET6, socket.SOCK_STREAM,
                                                      socket.IPPROTO_TCP, "", target))
    share.socket.socket.side_effect = [nullcontext(ipv6), nullcontext(ipv4)]
    if connect_failed:
        ipv6.connect.side_effect = OSError()
        assert share.resolve_anchor_uid(SHORT) == UID
        ipv4.connect.assert_called_once_with(("93.184.216.34", 443))
    else:
        tls.sendall.side_effect = TimeoutError()
        with pytest.raises(share.ShareProfileError) as error:
            share.resolve_anchor_uid(SHORT)
        assert error.value.retryable
        ipv4.connect.assert_not_called()
    ipv6.connect.assert_called_once_with(target)
    assert 0 < ipv6.settimeout.call_args_list[0].args[0] <= 2.5
    context.wrap_socket.assert_called_once()
    tls.sendall.assert_called_once()


@pytest.mark.parametrize("address", [
    "127.0.0.1", "192.168.1.1", "10.1.2.3", "169.254.169.254", "198.18.0.1",
    "100.64.0.1", "224.0.0.1", "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1",
])
def test_private_answers_never_connect(address):
    fake_connection(address)
    with pytest.raises(share.ShareProfileError) as error:
        share.resolve_anchor_uid(SHORT)
    assert error.value.retryable
    share.socket.socket.assert_not_called()


def test_no_late_connection_after_dns_exhausts_budget():
    raw, tls, _ = fake_connection("93.184.216.34")
    with pytest.raises(TimeoutError):
        share._exchange(SHORT, time.monotonic() - 1)
    raw.connect.assert_not_called()
    tls.sendall.assert_not_called()


def test_duplicate_location_headers_and_unbounded_headers_fail_closed():
    header = f"HTTP/1.1 302 Found\r\nLocation: {LONG}\r\nlocation: {LONG}\r\n\r\n"
    fake_connection("93.184.216.34", header.encode())
    with pytest.raises(share.ShareProfileError) as error:
        share.resolve_anchor_uid(SHORT)
    assert error.value.code == "share_not_profile"
    body = BytesIO(b"HTTP/1.1 302 Found\r\nX-Large: " + b"x" * 32000)
    tls = Mock()
    tls.recv.side_effect = body.read
    with pytest.raises(OSError):
        share._headers(tls, time.monotonic() + 5)
    assert body.tell() == 16 * 1024
