"""Verify nested ES module subdirectories under /admin and /pickup are served safely."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from nnos.v3_server.routers.webapp import router as webapp_router


def test_nested_admin_and_pickup_modules_served() -> None:
    app = FastAPI()
    app.include_router(webapp_router)
    client = TestClient(app)

    r1 = client.get("/admin/tabs/system.js")
    assert r1.status_code == 200
    assert "javascript" in r1.headers.get("content-type", "")

    r2 = client.get("/pickup/modules/cards.js")
    assert r2.status_code == 200
    assert "javascript" in r2.headers.get("content-type", "")

    # Path traversal must be blocked
    r3 = client.get("/admin/../../__init__.py")
    assert r3.status_code == 404
