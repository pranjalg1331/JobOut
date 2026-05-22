"""Fixture builders for comparison-engine tests.

Tiny helpers so each test reads as the *interesting* case, not boilerplate.
"""

from __future__ import annotations

from datetime import datetime, timezone

from job_filter_check.models import (
    ExtractedJobPosting,
    PostingExperience,
    PostingLocation,
    PostingSource,
    PostingWorkAuth,
    Profile,
    ProfileLocation,
    WorkAuthorization,
)

NOW = datetime(2026, 5, 11, tzinfo=timezone.utc)


def make_profile(
    *,
    cities: list[str] | None = None,
    relocate_cities: list[str] | None = None,
    auth: list[tuple[str, str]] | None = None,
    yoe: float = 6,
) -> Profile:
    """Build a profile with the v0.1 filter-relevant fields set."""
    locations = [
        ProfileLocation(city=c, country="India", willingToRelocate=False)
        for c in (cities or ["Bangalore"])
    ] + [
        ProfileLocation(city=c, country="India", willingToRelocate=True)
        for c in (relocate_cities or [])
    ]
    work_auth = [
        WorkAuthorization(country=country, status=status)  # type: ignore[arg-type]
        for country, status in (auth or [("India", "citizen")])
    ]
    return Profile(
        id="test",
        name="Test profile",
        locations=locations,
        workAuthorization=work_auth,
        totalYearsExperience=yoe,
        createdAt=NOW,
        updatedAt=NOW,
    )


def make_posting(
    *,
    type: str = "onsite",
    cities: list[str] | None = None,
    countries: list[str] | None = None,
    min_years: float | None = None,
    auth_required: bool = False,
    auth_countries: list[str] | None = None,
    sponsorship_offered: bool | None = None,
) -> ExtractedJobPosting:
    return ExtractedJobPosting(
        title="Software Engineer",
        company="Acme",
        location=PostingLocation(
            type=type,  # type: ignore[arg-type]
            cities=cities or [],
            countries=countries or [],
        ),
        workAuthorization=PostingWorkAuth(
            required=auth_required,
            countries=auth_countries or [],
            sponsorshipOffered=sponsorship_offered,
        ),
        experience=PostingExperience(minYears=min_years),
        source=PostingSource(
            url="https://example.com/job/1",
            site="test",
            extractor="tier1",
            confidence=1.0,
        ),
    )
