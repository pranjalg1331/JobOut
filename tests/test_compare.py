"""Unit tests for the deterministic comparison engine.

Engine emits Findings with codes (NO_AUTH, LOCATION_MISMATCH, YOE_GAP, …);
the engine calls `finalize_verdict` internally so tests see the final
shape (severity, type, reason all populated, overall recomputed).
"""

from __future__ import annotations

from job_filter_check.compare import compare

from .fixtures import make_posting, make_profile


def _codes(verdict) -> set[str]:
    return {f.code for f in verdict.findings}


def _severities(verdict) -> set[str]:
    return {f.severity for f in verdict.findings}


# -- Happy path ------------------------------------------------------------


def test_full_match_yields_match_verdict() -> None:
    profile = make_profile(cities=["Bangalore"], yoe=6)
    posting = make_posting(cities=["Bangalore"], countries=["India"], min_years=4)
    v = compare(profile, posting)
    assert v.overall == "MATCH"
    assert v.findings == []


# -- Location -------------------------------------------------------------


def test_onsite_in_unlisted_city_emits_location_mismatch_red() -> None:
    profile = make_profile(cities=["Bangalore"])
    posting = make_posting(cities=["San Francisco"], countries=["United States"])
    v = compare(profile, posting)
    assert v.overall == "FILTER"
    assert "LOCATION_MISMATCH" in _codes(v)
    f = next(f for f in v.findings if f.code == "LOCATION_MISMATCH")
    assert f.severity == "RED"
    assert f.type == "location"
    assert "San Francisco" in f.reason


def test_remote_role_skips_location_check() -> None:
    profile = make_profile(cities=["Bangalore"])
    posting = make_posting(type="remote", cities=[], countries=[])
    v = compare(profile, posting)
    assert "LOCATION_MISMATCH" not in _codes(v)


def test_country_match_skips_location_mismatch() -> None:
    profile = make_profile(cities=["Bangalore"])
    posting = make_posting(cities=["Hyderabad"], countries=["India"])
    v = compare(profile, posting)
    assert v.overall == "MATCH"


def test_relocate_city_counts_as_a_match() -> None:
    profile = make_profile(cities=["Bangalore"], relocate_cities=["Pune"])
    posting = make_posting(cities=["Pune"], countries=["India"])
    v = compare(profile, posting)
    assert v.overall == "MATCH"


# -- Work authorization ---------------------------------------------------


def test_no_auth_for_required_country_emits_no_auth() -> None:
    profile = make_profile(auth=[("India", "citizen")])
    posting = make_posting(
        cities=["New York"],
        countries=["United States"],
        auth_required=True,
        auth_countries=["United States"],
    )
    v = compare(profile, posting)
    assert "NO_AUTH" in _codes(v)
    f = next(f for f in v.findings if f.code == "NO_AUTH")
    assert f.severity == "RED"
    assert f.type == "workAuthorization"
    assert f.vars.country == "United States"


def test_sponsorship_offered_means_no_auth_finding() -> None:
    profile = make_profile(
        cities=["San Francisco"],
        auth=[("United States", "sponsorship-needed")],
    )
    posting = make_posting(
        cities=["San Francisco"],
        countries=["United States"],
        auth_required=True,
        auth_countries=["United States"],
        sponsorship_offered=True,
    )
    v = compare(profile, posting)
    assert "NO_AUTH" not in _codes(v)


def test_no_work_auth_info_in_posting_means_no_finding() -> None:
    profile = make_profile()
    posting = make_posting(cities=["Bangalore"], countries=["India"], min_years=3)
    v = compare(profile, posting)
    assert "NO_AUTH" not in _codes(v)


# -- Experience ------------------------------------------------------------


def test_experience_two_years_short_emits_yoe_gap() -> None:
    profile = make_profile(yoe=4)
    posting = make_posting(cities=["Bangalore"], countries=["India"], min_years=6)
    v = compare(profile, posting)
    assert "YOE_GAP" in _codes(v)
    f = next(f for f in v.findings if f.code == "YOE_GAP")
    assert f.severity == "RED"
    assert f.vars.required == 6
    assert f.vars.candidate == 4


def test_experience_exact_match_emits_nothing() -> None:
    profile = make_profile(yoe=6)
    posting = make_posting(cities=["Bangalore"], countries=["India"], min_years=6)
    v = compare(profile, posting)
    assert "YOE_GAP" not in _codes(v)
    assert v.overall == "MATCH"


def test_experience_candidate_has_more_emits_nothing() -> None:
    # Candidate has 10 years, role wants 6. No gap.
    profile = make_profile(yoe=10)
    posting = make_posting(cities=["Bangalore"], countries=["India"], min_years=6)
    v = compare(profile, posting)
    assert "YOE_GAP" not in _codes(v)


def test_experience_one_year_short_still_emits_yoe_gap() -> None:
    profile = make_profile(yoe=5)
    posting = make_posting(cities=["Bangalore"], countries=["India"], min_years=6)
    v = compare(profile, posting)
    assert "YOE_GAP" in _codes(v)


# -- Remote preference ----------------------------------------------------


def test_remote_only_profile_flags_onsite_role() -> None:
    profile = make_profile(cities=["Bangalore"])
    profile.remotePreference = "remote-only"
    posting = make_posting(cities=["Bangalore"], countries=["India"])  # onsite
    v = compare(profile, posting)
    assert "REMOTE_MISMATCH" in _codes(v)


def test_remote_only_profile_okay_with_remote_role() -> None:
    profile = make_profile(cities=["Bangalore"])
    profile.remotePreference = "remote-only"
    posting = make_posting(type="remote", cities=[], countries=[])
    v = compare(profile, posting)
    assert "REMOTE_MISMATCH" not in _codes(v)


def test_hybrid_profile_does_not_emit_remote_mismatch() -> None:
    profile = make_profile(cities=["Bangalore"])
    profile.remotePreference = "hybrid"
    posting = make_posting(cities=["Bangalore"], countries=["India"])
    v = compare(profile, posting)
    assert "REMOTE_MISMATCH" not in _codes(v)


def test_experience_unspecified_means_no_check() -> None:
    profile = make_profile(yoe=2)
    posting = make_posting(cities=["Bangalore"], countries=["India"], min_years=None)
    v = compare(profile, posting)
    assert "YOE_GAP" not in _codes(v)


# -- Verdict aggregation + caps -------------------------------------------


def test_multiple_red_findings_aggregate_into_filter() -> None:
    profile = make_profile(cities=["Bangalore"], auth=[("India", "citizen")], yoe=2)
    posting = make_posting(
        cities=["San Francisco"],
        countries=["United States"],
        auth_required=True,
        auth_countries=["United States"],
        sponsorship_offered=False,
        min_years=8,
    )
    v = compare(profile, posting)
    assert v.overall == "FILTER"
    assert {"NO_AUTH", "LOCATION_MISMATCH", "YOE_GAP"} <= _codes(v)


def test_findings_have_rendered_reasons() -> None:
    profile = make_profile(yoe=4)
    posting = make_posting(cities=["Bangalore"], countries=["India"], min_years=8)
    v = compare(profile, posting)
    assert v.findings
    for f in v.findings:
        assert f.reason, f"finding {f.code} should have a rendered reason"
        # No template placeholders should leak through.
        assert "{" not in f.reason


def test_red_cap_at_3() -> None:
    # Force four blocking countries on the work-auth check; only 3 of the
    # resulting NO_AUTH findings should make it through.
    profile = make_profile(auth=[("India", "citizen")])
    posting = make_posting(
        cities=["NY"],
        countries=["United States"],
        auth_required=True,
        auth_countries=["United States", "United Kingdom", "Germany", "Japan"],
    )
    v = compare(profile, posting)
    red_count = sum(1 for f in v.findings if f.severity == "RED")
    assert red_count <= 3


def test_verdict_has_generated_timestamp() -> None:
    profile = make_profile()
    posting = make_posting(cities=["Bangalore"], countries=["India"])
    v = compare(profile, posting)
    assert v.generatedAt is not None
