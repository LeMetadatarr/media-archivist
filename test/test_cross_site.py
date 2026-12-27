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

from media_archivist.server.app import create_app  # noqa: E402
from media_archivist.storage import EnvelopeJsonStorage  # noqa: E402
from media_archivist.server import auth  # noqa: E402


FOREIGN_HEADERS = {
    "Origin": "https://evil.example",
    "Sec-Fetch-Site": "cross-site",
}


def _no_network(*args, **kwargs):
    raise RuntimeError("network access is disabled in this test")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv(auth.ENV_KEY, raising=False)
    monkeypatch.delenv(auth.ENV_EXEMPT, raising=False)
    db_path = tmp_path / "db.json"
    EnvelopeJsonStorage(str(db_path)).store()
    app = create_app(str(db_path))
    with patch.object(socket, "create_connection", side_effect=_no_network), patch.object(
        socket.socket, "connect", side_effect=_no_network
    ):
        yield TestClient(app)


def _operations(app):
    for path, methods in app.openapi()["paths"].items():
        for method in ("POST", "PATCH", "DELETE", "PUT"):
            if method.lower() in methods:
                yield method, path


def _concrete(path):
    return re.sub(r"\{[^}/]+(?::[^}/]+)?\}", "x", path)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="media-archivist#137: state-changing routes do not all refuse a foreign Origin",
)
def test_every_state_changing_route_refuses_a_foreign_origin(client):
    not_refused = {}
    for method, path in _operations(client.app):
        response = client.request(
            method, _concrete(path), data={}, headers=FOREIGN_HEADERS
        )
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
