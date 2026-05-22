"""End-to-end test for POST /analyze through the FastAPI app."""

from __future__ import annotations

from fastapi.testclient import TestClient

from job_filter_check.main import app

from .fixtures import make_posting, make_profile

client = TestClient(app)


def test_analyze_returns_verdict_payload() -> None:
    profile = make_profile(cities=["Bangalore"], yoe=6)
    posting = make_posting(
        cities=["Bangalore"], countries=["India"], min_years=4
    )
    response = client.post(
        "/analyze",
        json={
            "profile": profile.model_dump(mode="json"),
            "posting": posting.model_dump(mode="json"),
        },
        headers={"X-Device-Id": "test-device-analyze"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["overall"] == "MATCH"
    assert body["findings"] == []
    # Removed shape — should NOT be present.
    assert "hardMismatches" not in body
    assert "softMismatches" not in body
    assert "matches" not in body
    assert "generatedAt" in body


def test_analyze_returns_red_findings_for_wrong_location_and_auth() -> None:
    profile = make_profile(cities=["Bangalore"], auth=[("India", "citizen")])
    posting = make_posting(
        cities=["San Francisco"],
        countries=["United States"],
        auth_required=True,
        auth_countries=["United States"],
        sponsorship_offered=False,
    )
    response = client.post(
        "/analyze",
        json={
            "profile": profile.model_dump(mode="json"),
            "posting": posting.model_dump(mode="json"),
        },
        headers={"X-Device-Id": "test-device-analyze"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["overall"] == "FILTER"
    codes = {f["code"] for f in body["findings"]}
    assert "LOCATION_MISMATCH" in codes
    assert "NO_AUTH" in codes
    # Each finding has a server-rendered reason.
    for f in body["findings"]:
        assert f["reason"]
