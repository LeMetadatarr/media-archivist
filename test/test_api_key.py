# SPDX-License-Identifier: Apache-2.0
"""Optional API key: X-Api-Key or ?apikey=, local and Tailscale peers exempt."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("jinja2")
from fastapi.testclient import TestClient  # noqa: E402

from media_archivist.server import auth  # noqa: E402
from media_archivist.server.app import create_app  # noqa: E402

KEY = "0123456789abcdef0123456789abcdef"
OUTSIDE = ("203.0.113.7", 50000)


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    monkeypatch.delenv(auth.ENV_KEY, raising=False)
    monkeypatch.delenv(auth.ENV_EXEMPT, raising=False)
    return str(tmp_path / "db.json")


def _client(db_path, peer=OUTSIDE):
    return TestClient(create_app(db_path), client=peer)


def test_off_by_default(db_path):
    with _client(db_path) as c:
        assert c.get("/stats").status_code == 200
        assert c.get("/ui/entries").status_code == 200


def test_outside_peer_needs_the_key(db_path, monkeypatch):
    monkeypatch.setenv(auth.ENV_KEY, KEY)
    with _client(db_path) as c:
        r = c.get("/stats")
        assert r.status_code == 401 and r.json() == {"detail": "invalid or missing API key"}
        assert c.get("/stats", headers={"X-Api-Key": KEY}).status_code == 200
        assert c.get("/stats", headers={"x-api-key": KEY}).status_code == 200
        assert c.get(f"/stats?apikey={KEY}").status_code == 200
        assert c.get("/stats", headers={"X-Api-Key": KEY + "x"}).status_code == 401
        assert c.get("/stats?apikey=").status_code == 401
        assert c.post("/archive", json={"url": "https://x"}).status_code == 401
        assert c.get("/ui/entries").status_code == 401


def test_healthz_stays_open(db_path, monkeypatch):
    monkeypatch.setenv(auth.ENV_KEY, KEY)
    with _client(db_path) as c:
        assert c.get("/healthz").status_code == 200
        assert c.get("/healthz/").status_code == 401


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "10.1.2.3", "172.16.0.1",
                                  "172.31.255.255", "192.168.1.107", "100.124.67.49",
                                  "fd7a:115c:a1e0::1", "::ffff:192.168.1.5"])
def test_local_and_tailscale_peers_are_exempt(db_path, monkeypatch, peer):
    monkeypatch.setenv(auth.ENV_KEY, KEY)
    with _client(db_path, (peer, 1)) as c:
        assert c.get("/stats").status_code == 200


@pytest.mark.parametrize("peer", ["203.0.113.7", "172.32.0.1", "100.128.0.1",
                                  "2001:db8::1", "::ffff:203.0.113.1", "testclient", ""])
def test_other_peers_are_not_exempt(db_path, monkeypatch, peer):
    monkeypatch.setenv(auth.ENV_KEY, KEY)
    with _client(db_path, (peer, 1)) as c:
        assert c.get("/stats").status_code == 401


@pytest.mark.parametrize("header", ["X-Forwarded-For", "Forwarded", "X-Real-IP"])
def test_forwarded_requests_are_never_exempt(db_path, monkeypatch, header):
    monkeypatch.setenv(auth.ENV_KEY, KEY)
    with _client(db_path, ("192.168.1.10", 1)) as c:
        assert c.get("/stats", headers={header: "203.0.113.7"}).status_code == 401
        assert c.get("/stats", headers={header: "203.0.113.7", "X-Api-Key": KEY}).status_code == 200


def test_exempt_ranges_are_configurable(db_path, monkeypatch):
    monkeypatch.setenv(auth.ENV_KEY, KEY)
    monkeypatch.setenv(auth.ENV_EXEMPT, "203.0.113.0/24")
    with _client(db_path) as c:
        assert c.get("/stats").status_code == 200
    with _client(db_path, ("127.0.0.1", 1)) as c:
        assert c.get("/stats").status_code == 401
    monkeypatch.setenv(auth.ENV_EXEMPT, "")
    with _client(db_path, ("127.0.0.1", 1)) as c:
        assert c.get("/stats").status_code == 401


def test_bad_exempt_range_fails_at_start(db_path, monkeypatch):
    monkeypatch.setenv(auth.ENV_KEY, KEY)
    monkeypatch.setenv(auth.ENV_EXEMPT, "not-a-network")
    with pytest.raises(ValueError):
        create_app(db_path)


def test_key_comparison_is_exact():
    a = auth.ApiKeyAuth(KEY)
    assert a.matches(KEY)
    assert not a.matches(KEY[:-1]) and not a.matches(KEY.upper()) and not a.matches(None)
    assert not auth.ApiKeyAuth(None).matches("")


def test_compose_file_exempts_loopback_only():
    """Inside Docker the peer is the bridge gateway, so private ranges must not be exempt."""
    import ipaddress
    import re
    from pathlib import Path

    text = (Path(__file__).parent.parent / "deploy" / "docker-compose.yml").read_text()
    m = re.search(r"MEDIA_ARCHIVIST_AUTH_EXEMPT:\s*[\"']?([^\"'\n]*)", text)
    assert m, "docker-compose.yml must set MEDIA_ARCHIVIST_AUTH_EXEMPT explicitly"
    nets = auth.parse_networks(m.group(1))
    assert nets
    assert all(n.is_loopback for n in nets)
    assert not any(ipaddress.ip_address("172.18.0.1") in n for n in nets if n.version == 4)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="media-archivist#220")
def test_docker_run_example_does_not_exempt_the_local_network():
    """The image and Compose must use the same loopback-only exempt list."""
    import ipaddress
    import re
    from pathlib import Path

    root = Path(__file__).parent.parent
    image = (root / "deploy" / "Dockerfile").read_text()
    page = (root / "docs" / "deploy.md").read_text()
    example = re.search(r"docker run .*?```", page, re.S).group()
    assert "MEDIA_ARCHIVIST_AUTH_EXEMPT" in image + example

    match = re.search(r"^ENV MEDIA_ARCHIVIST_AUTH_EXEMPT=(\S+)$", image, re.M)
    assert match, "deploy/Dockerfile must set the exempt list"
    image_nets = auth.parse_networks(match.group(1))
    compose = (root / "deploy" / "docker-compose.yml").read_text()
    compose_match = re.search(
        r"MEDIA_ARCHIVIST_AUTH_EXEMPT:\s*[\"']?([^\"'\n]*)", compose
    )
    assert compose_match, "docker-compose.yml must set MEDIA_ARCHIVIST_AUTH_EXEMPT explicitly"
    compose_nets = auth.parse_networks(compose_match.group(1))
    assert image_nets == compose_nets
    assert image_nets
    assert all(n.is_loopback for n in image_nets)
    assert not any(
        ipaddress.ip_address("172.18.0.1") in n
        for n in image_nets
        if n.version == 4
    )


HOST_TRICKS = ("x/healthz#", "x/healthz?", "x/api/v1/healthz#")


@pytest.mark.parametrize("host", HOST_TRICKS)
def test_host_header_cannot_pose_as_an_open_path(db_path, monkeypatch, host):
    monkeypatch.setenv(auth.ENV_KEY, KEY)
    monkeypatch.setenv(auth.ENV_EXEMPT, "")
    with _client(db_path) as c:
        bad = {"Host": host}
        assert c.get("/api/v1/settings", headers=bad).status_code == 401
        assert c.patch("/api/v1/settings", headers=bad,
                       json={"youtube_request_spacing": 0}).status_code == 401
        assert c.post("/api/v1/entries/" + "a" * 40 + "/link", headers=bad).status_code == 401
        assert c.get("/api/v1/settings", headers={"X-Api-Key": KEY}).status_code == 200
