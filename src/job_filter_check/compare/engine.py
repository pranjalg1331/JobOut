"""Deterministic comparison engine — produces Findings with codes.

Used in mock mode (when no Gemini key is set) and as a fallback when the
LLM call fails. Emits the same Finding shape as the LLM path; reasons
are server-rendered by templates.

v0.1 covers four dimensions deterministically: workAuthorization,
location, remote, experience. Salary/skills/education are LLM-only today
because the deterministic engine doesn't have semantic skill matching.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..models import ExtractedJobPosting, Finding, FindingVars, Profile, Verdict
from ..templates import finalize_verdict, normalise_city, normalise_country


def compare(profile: Profile, posting: ExtractedJobPosting) -> Verdict:
    """Run every filter in the prompt order, return a finalized Verdict."""
    findings: list[Finding] = []
    findings.extend(_check_work_authorization(profile, posting))
    findings.extend(_check_location(profile, posting))
    findings.extend(_check_remote(profile, posting))
    findings.extend(_check_experience(profile, posting))

    verdict = Verdict(
        overall="MATCH",
        findings=findings,
        generatedAt=datetime.now(tz=timezone.utc),
    )
    return finalize_verdict(verdict, profile, posting)


# -- Filters ----------------------------------------------------------------


def _check_work_authorization(
    profile: Profile, posting: ExtractedJobPosting
) -> list[Finding]:
    auth = posting.workAuthorization
    if not auth.required and not auth.countries:
        return []

    target_countries = auth.countries or posting.location.countries
    if not target_countries:
        return []

    profile_auth = {
        normalise_country(w.country): w for w in profile.workAuthorization
    }
    findings: list[Finding] = []
    for country in target_countries:
        prof = profile_auth.get(normalise_country(country))
        blocked = False
        if prof is None:
            blocked = True
        elif prof.status == "sponsorship-needed" and auth.sponsorshipOffered is False:
            blocked = True
        if blocked:
            findings.append(_f("NO_AUTH", country=country))
    return findings


def _check_location(profile: Profile, posting: ExtractedJobPosting) -> list[Finding]:
    loc = posting.location
    if loc.type == "remote":
        return []
    if not profile.locations:
        return []
    if not loc.cities and not loc.countries:
        return []

    profile_cities = {normalise_city(p.city) for p in profile.locations if p.city}
    profile_countries = {
        normalise_country(p.country) for p in profile.locations if p.country
    }
    posting_cities = {normalise_city(c) for c in loc.cities if c}
    posting_countries = {normalise_country(c) for c in loc.countries if c}

    if profile_cities & posting_cities:
        return []
    if profile_countries & posting_countries:
        return []

    where = ", ".join(loc.cities) if loc.cities else ", ".join(loc.countries)
    return [_f("LOCATION_MISMATCH", location=where)]


def _check_remote(profile: Profile, posting: ExtractedJobPosting) -> list[Finding]:
    if profile.remotePreference != "remote-only":
        return []
    if posting.location.type == "remote":
        return []
    return [_f("REMOTE_MISMATCH", posting_mode=posting.location.type)]


def _check_experience(profile: Profile, posting: ExtractedJobPosting) -> list[Finding]:
    if posting.experience.minYears is None:
        return []
    delta = posting.experience.minYears - profile.totalYearsExperience
    # Strict gap — equal YOE is NOT a finding. Ever.
    if delta <= 0:
        return []
    return [
        _f(
            "YOE_GAP",
            required=float(posting.experience.minYears),
            candidate=float(profile.totalYearsExperience),
        )
    ]


# -- Helpers ----------------------------------------------------------------


def _f(code, **vars_kwargs) -> Finding:
    """Build a Finding for the given code. Type/severity/reason are set
    by finalize_verdict; we only fill code + vars here."""
    return Finding(
        type="workAuthorization",  # overwritten by finalize_verdict
        code=code,
        severity="RED",  # overwritten
        vars=FindingVars(**vars_kwargs),
    )


__all__ = ["compare"]
