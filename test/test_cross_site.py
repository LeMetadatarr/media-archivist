# SPDX-License-Identifier: Apache-2.0
"""Cross-site requests must not change media-archivist state."""
from __future__ import annotations

import re
import socket
from unittest.mock import patch

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("jinja2")
from fastapi.testclient import TestClient  # noqa: E402

from media_archivist import indexdb  # noqa: E402
from media_archivist.server import auth  # noqa: E402
from media_archivist.server.app import create_app  # noqa: E402
from media_archivist.storage import EnvelopeJsonStorage  # noqa: E402


FOREIGN_HEADERS = [
    {"Origin": "https://evil.example"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
]


def _no_network(*args, **kwargs):
    raise RuntimeError("network access is disabled in this test")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv(auth.ENV_KEY, raising=False)
    monkeypatch.delenv(auth.ENV_EXEMPT, raising=False)
    db_path = tmp_path / "db.json"
    EnvelopeJsonStorage(str(db_path)).store()
    app = create_app(str(db_path))
    with (
        patch.object(socket, "create_connection", side_effect=_no_network),
        patch.object(socket.socket, "connect", side_effect=_no_network),
    ):
        with TestClient(app) as test_client:
            yield test_client
    indexdb.close_all()


def _operations(app):
    for path, methods in app.openapi()["paths"].items():
        for method in ("POST", "PATCH", "DELETE", "PUT"):
            if method.lower() in methods:
                yield method, path


def _concrete(path):
    return re.sub(r"\{[^}/]+(?::[^}/]+)?\}", "x", path)


@pytest.mark.parametrize("headers", FOREIGN_HEADERS)
def test_every_state_changing_route_refuses_a_foreign_origin(client, headers):
    operations = list(_operations(client.app))
    assert len(operations) >= 45
    not_refused = {}
    for method, path in operations:
        response = client.request(method, _concrete(path), data={}, headers=headers)
        if response.status_code != 403:
            not_refused[f"{method} {path}"] = response.status_code
    assert not not_refused, f"routes without an origin refusal: {not_refused}"


def test_headerless_state_changing_request_still_works(client):
    response = client.post("/ui/quarantine/bulk/accept", data=[])
    assert response.status_code == 200, response.text


def test_cross_site_json_preflight_is_not_allowed(client):
    response = client.options(
        "/api/v1/downloads",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert response.status_code == 405
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://testserver", "Sec-Fetch-Site": "cross-site"},
        {"Origin": "http://testserver.evil.example"},
        {"Origin": "http://testserver:8001"},
        {"Origin": "http://[evil"},
        {"Origin": "null"},
        {"Origin": "null", "Host": ""},
        {"Origin": ""},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
def test_foreign_browser_headers_are_refused(client, headers):
    response = client.post("/ui/quarantine/bulk/accept", data=[], headers=headers)
    assert response.status_code == 403, response.text


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://testserver"},
        {"Sec-Fetch-Site": "same-origin"},
        {"Sec-Fetch-Site": "none"},
        {
            "Origin": "https://public.example",
            "X-Forwarded-Host": "public.example",
        },
        {
            "Origin": "https://public.example",
            "X-Forwarded-Host": "public.example, inner.example",
        },
    ],
)
def test_same_site_browser_headers_are_allowed(client, headers):
    response = client.post("/ui/quarantine/bulk/accept", data=[], headers=headers)
    assert response.status_code == 200, response.text


def test_an_api_key_does_not_open_a_cross_site_write(client, monkeypatch):
    monkeypatch.setenv(auth.ENV_KEY, "secret")
    app = create_app(client.app.state.db_path)
    keyed = TestClient(app, headers={"X-Api-Key": "secret"})
    path = "/ui/quarantine/bulk/accept"
    assert keyed.post(path).status_code == 200
    assert keyed.post(path, headers={"Origin": "https://evil.example"}).status_code == 403


def test_a_cross_site_read_is_not_refused(client):
    response = client.get("/entries", headers={"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 200, response.text
