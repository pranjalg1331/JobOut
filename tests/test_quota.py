"""Quota tests — both the module functions and the HTTP endpoints."""

from __future__ import annotations

import os
import uuid

from fastapi.testclient import TestClient

from job_filter_check.main import app
from job_filter_check.quota import consume_one, status_for

client = TestClient(app)


def _new_uuid() -> str:
    return uuid.uuid4().hex


# -- Module-level ---------------------------------------------------------


def test_first_consume_increments_to_one() -> None:
    device = _new_uuid()
    q = consume_one(device)
    assert q.ok is True
    assert q.used == 1
    assert q.remaining == q.limit - 1


def test_status_does_not_increment() -> None:
    device = _new_uuid()
    consume_one(device)  # used = 1
    before = status_for(device)
    again = status_for(device)
    assert before.used == again.used == 1


def test_consume_blocks_at_limit() -> None:
    # Smaller limit for this test so we don't burn 100 increments.
    os.environ["JFC_FREE_TIER_LIMIT"] = "3"
    try:
        device = _new_uuid()
        assert consume_one(device).ok is True  # 1
        assert consume_one(device).ok is True  # 2
        assert consume_one(device).ok is True  # 3
        denied = consume_one(device)            # 4 — should be blocked
        assert denied.ok is False
        assert denied.used == 3                # counter not bumped past limit
        assert denied.remaining == 0
    finally:
        del os.environ["JFC_FREE_TIER_LIMIT"]


# -- HTTP endpoints -------------------------------------------------------


def test_quota_consume_endpoint_missing_header_400() -> None:
    res = client.post("/quota/consume")
    assert res.status_code == 400


def test_quota_consume_endpoint_returns_quota_headers() -> None:
    device = _new_uuid()
    res = client.post("/quota/consume", headers={"X-Device-Id": device})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["used"] >= 1
    # Quota headers echoed back.
    assert "x-quota-used" in {k.lower() for k in res.headers}
    assert "x-quota-limit" in {k.lower() for k in res.headers}


def test_quota_status_endpoint() -> None:
    device = _new_uuid()
    client.post("/quota/consume", headers={"X-Device-Id": device})
    res = client.get("/quota/status", headers={"X-Device-Id": device})
    assert res.status_code == 200
    assert res.json()["used"] == 1


def test_extract_without_device_id_400() -> None:
    res = client.post(
        "/extract",
        json={"url": "https://x.com", "text": "hello"},
    )
    assert res.status_code == 400
