import pytest
from fastapi import Request

from modules.utils.request import get_client_ip


PEER = "198.51.100.20"


def make_request(*headers: tuple[str, str], client: tuple[str, int] | None = (PEER, 4321)):
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers],
            "client": client,
        }
    )


def test_forwarding_headers_a_client_can_set_are_ignored():
    request = make_request(("X-Forwarded-For", "203.0.113.8"), ("X-Real-IP", "203.0.113.9"))
    assert get_client_ip(request) == PEER


def test_a_single_valid_cf_connecting_ip_is_the_client():
    request = make_request(
        ("CF-Connecting-IP", " 192.0.2.10\t"),
        ("X-Forwarded-For", "203.0.113.8"),
        ("X-Real-IP", "203.0.113.9"),
    )
    assert get_client_ip(request) == "192.0.2.10"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2001:DB8:0:0::1", "2001:db8::1"),
        ("::ffff:192.0.2.10", "192.0.2.10"),
        ("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff"),
    ],
)
def test_cf_connecting_ip_is_normalised(value: str, expected: str):
    client_ip = get_client_ip(make_request(("CF-Connecting-IP", value)))
    assert client_ip == expected
    assert len(client_ip) <= 45


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(
            [("CF-Connecting-IP", "192.0.2.10"), ("CF-Connecting-IP", "192.0.2.11")], id="two"
        ),
        pytest.param([("CF-Connecting-IP", "192.0.2.10, 192.0.2.11")], id="list"),
        pytest.param([("CF-Connecting-IP", "not-an-ip")], id="garbage"),
        pytest.param([("CF-Connecting-IP", "")], id="empty"),
        pytest.param([("CF-Connecting-IP", "fe80::1%eth0")], id="zone"),
        pytest.param([("CF-Connecting-IP", "192.0.2.10" + "x" * 100)], id="long"),
    ],
)
def test_an_unusable_cf_connecting_ip_falls_back_to_the_peer(headers: list[tuple[str, str]]):
    assert get_client_ip(make_request(*headers)) == PEER


def test_no_peer_and_no_header_is_unknown():
    assert get_client_ip(make_request(("X-Forwarded-For", "203.0.113.8"), client=None)) == "unknown"
