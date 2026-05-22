"""Smoke tests for POST /extract in mock-LLM mode.

When mock mode is on, /extract returns a regex-based ExtractedJobPosting.
We just confirm the endpoint is wired and returns the expected fields.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from job_filter_check.main import app

client = TestClient(app)

SAMPLE_PAGE = """
Senior Backend Engineer
Acme Corp
Remote (US only)

About the role:
We are looking for a Senior Backend Engineer with 5+ years of experience
to join our growing platform team. You will work with Python, Postgres,
and Kafka.

You must have US work authorization. We do not offer visa sponsorship.
"""


def test_extract_returns_posting_in_mock_mode() -> None:
    response = client.post(
        "/extract",
        json={
            "url": "https://example.com/jobs/123",
            "title": "Senior Backend Engineer at Acme",
            "text": SAMPLE_PAGE,
        },
        headers={"X-Device-Id": "test-device-extract-1"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["title"]
    assert body["company"]
    # The mock regex should pick up the "5+ years" pattern.
    assert body["experience"]["minYears"] == 5
    # Sponsorship explicitly denied → sponsorshipOffered = false.
    assert body["workAuthorization"]["required"] is True
    assert body["workAuthorization"]["sponsorshipOffered"] is False
    # Trace id should be echoed.
    assert "x-trace-id" in {k.lower() for k in response.headers}


def test_extract_handles_empty_text_without_crashing() -> None:
    response = client.post(
        "/extract",
        json={"url": "https://example.com/x", "text": ""},
        headers={"X-Device-Id": "test-device-extract-2"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["title"]  # mock fills with fallback
