"""Server-side rendering of finding reasons.

The LLM emits structured findings (code + vars). Human-readable text is
built here — keeps the LLM output tiny and the wording consistent across
calls.

Each FindingCode has:
  - A fixed `type` (dimension) and `severity` — backend re-derives these
    from the code regardless of what the LLM produced, so the LLM can't
    accidentally mismatch them.
  - A reason template that interpolates from `FindingVars`.
"""

from __future__ import annotations

import re

from .models import (
    ExtractedJobPosting,
    FindingCode,
    FindingType,
    FindingVars,
    Profile,
    Severity,
    Verdict,
)

# Hard caps enforced server-side regardless of what the LLM produces.
MAX_RED_FINDINGS = 3
MAX_TOTAL_FINDINGS = 5

# City / country aliases. Used both by the deterministic engine and by
# finalize_verdict's defensive LOCATION_MISMATCH drop.
CITY_ALIASES: dict[str, str] = {
    "bengaluru": "bangalore",
    "bombay": "mumbai",
    "madras": "chennai",
    "calcutta": "kolkata",
    "poona": "pune",
    "nyc": "new york",
    "new york city": "new york",
    "sf": "san francisco",
    "la": "los angeles",
}

COUNTRY_ALIASES: dict[str, str] = {
    "uk": "united kingdom",
    "u.k.": "united kingdom",
    "u k": "united kingdom",
    "britain": "united kingdom",
    "great britain": "united kingdom",
    "england": "united kingdom",  # close enough for filter purposes
    "us": "united states",
    "u.s.": "united states",
    "u s": "united states",
    "usa": "united states",
    "u.s.a.": "united states",
    "america": "united states",
    "united states of america": "united states",
    "uae": "united arab emirates",
    "u.a.e.": "united arab emirates",
}

# Ordered weakest → strongest. Used to compare degrees server-side so the
# LLM can't fire EDUCATION_GAP at equality.
_DEGREE_ORDER = [
    "high-school",
    "bootcamp",
    "associate",
    "bachelor",
    "master",
    "phd",
]


def normalise_city(name: str | None) -> str:
    s = (name or "").strip().lower()
    return CITY_ALIASES.get(s, s)


def normalise_country(name: str | None) -> str:
    # Strip punctuation that varies across spellings ("U.S." vs "US").
    s = (name or "").strip().lower()
    # Collapse internal punctuation+whitespace runs to single spaces so
    # "U.S.A." and "U S A" both hit the same alias entry.
    s = re.sub(r"[\.\,]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return COUNTRY_ALIASES.get(s, s)


def _degree_rank(degree: str | None) -> int:
    if not degree:
        return -1
    s = degree.strip().lower().replace("'", "").replace("’", "")
    s = s.replace("'s", "").replace("s ", "").rstrip("s")
    # Light fuzzy: "bachelor", "bachelors", "bachelor's degree" all → "bachelor"
    for canonical in _DEGREE_ORDER:
        if canonical in s:
            return _DEGREE_ORDER.index(canonical)
    return -1

# Code → dimension type
CODE_TO_TYPE: dict[FindingCode, FindingType] = {
    "NO_AUTH": "workAuthorization",
    "LOCATION_MISMATCH": "location",
    "REMOTE_MISMATCH": "remote",
    "YOE_GAP": "experience",
    "SALARY_GAP": "salary",
    "MISSING_SKILLS": "requiredSkills",
    "EDUCATION_GAP": "education",
}

# Code → severity
CODE_TO_SEVERITY: dict[FindingCode, Severity] = {
    "NO_AUTH": "RED",
    "LOCATION_MISMATCH": "RED",
    "REMOTE_MISMATCH": "RED",
    "YOE_GAP": "RED",
    "SALARY_GAP": "RED",
    "MISSING_SKILLS": "YELLOW",
    "EDUCATION_GAP": "YELLOW",
}

# Per-code default confidence (0..1). Surfaced to the user in the popup.
# Higher = more certain this is a real filter. The LLM does not supply
# these — we set them server-side from the code.
CODE_TO_CONFIDENCE: dict[FindingCode, float] = {
    "NO_AUTH": 0.98,
    "LOCATION_MISMATCH": 0.95,
    "REMOTE_MISMATCH": 0.92,
    "YOE_GAP": 0.90,
    "SALARY_GAP": 0.85,
    "MISSING_SKILLS": 0.75,
    "EDUCATION_GAP": 0.70,
}

# Reason templates. Keep terse + consistent — these are what the user sees.
# MISSING_SKILLS is rendered specially because it conditionalises on which
# of the two skill lists are present.
_TEMPLATES: dict[FindingCode, str] = {
    "NO_AUTH": "No work authorization for {country}.",
    "LOCATION_MISMATCH": "Role is in {location}; not in your listed locations.",
    "REMOTE_MISMATCH": "Role is {posting_mode}; you only want remote work.",
    "YOE_GAP": "Requires {required:g} years; you have {candidate:g}.",
    "SALARY_GAP": (
        "Role pays up to {posting_max:g} {currency}; you expect "
        "{profile_expected:g} {currency}."
    ),
    "EDUCATION_GAP": "Requires {required_degree}; your highest is {candidate_degree}.",
}


def render_reason(code: FindingCode, vars: FindingVars) -> str:
    """Render the human-readable reason for a finding.

    Missing keys substitute a friendly "—" so we never crash on a
    half-populated vars object from the LLM. MISSING_SKILLS is rendered
    by a dedicated function because it conditionalises on which of the
    two skill lists is non-empty.
    """
    if code == "MISSING_SKILLS":
        return _render_missing_skills(vars)

    template = _TEMPLATES[code]
    data = vars.model_dump()
    rendered: dict[str, object] = {}
    for k, v in data.items():
        if v is None:
            rendered[k] = "—"
        elif isinstance(v, list):
            rendered[k] = ", ".join(str(x) for x in v) if v else "—"
        else:
            rendered[k] = v

    class _DefaultDict(dict):
        def __missing__(self, _key):
            return "—"

    try:
        return template.format_map(_DefaultDict(rendered))
    except (ValueError, IndexError):
        return code.replace("_", " ").lower().capitalize() + "."


def _render_missing_skills(vars: FindingVars) -> str:
    req = vars.required_skills or []
    pref = vars.preferred_skills or []
    parts = []
    if req:
        parts.append(f"required: {', '.join(req)}")
    if pref:
        parts.append(f"preferred: {', '.join(pref)}")
    if not parts:
        return "Skills missing."
    return "Skills missing — " + "; ".join(parts) + "."


def finalize_verdict(
    verdict: Verdict,
    profile: Profile | None = None,
    posting: ExtractedJobPosting | None = None,
) -> Verdict:
    """Apply server-side invariants to whatever the LLM (or mock) produced.

    - Drop findings the LLM hallucinated past our actual rules
      (see _is_spurious below).
    - With profile supplied: drop LOCATION_MISMATCH findings whose named
      location actually matches one of the candidate's locations under
      alias normalisation. Catches Bengaluru-vs-Bangalore false positives.
    - With profile + posting supplied: drop NO_AUTH findings the candidate
      is actually authorised for. Citizens / PR / visa-held for the target
      country are always cleared; sponsorship-needed cases are only kept
      when the posting EXPLICITLY denies sponsorship.
    - Re-derive `type` and `severity` from `code` so the LLM cannot
      mismatch them.
    - Render `reason` from `code` + `vars` using hardcoded templates.
    - Enforce caps: stop after MAX_RED_FINDINGS, truncate to MAX_TOTAL_FINDINGS.
    - Recompute `overall` from the final findings list.
    """
    kept = []
    red_count = 0
    for f in verdict.findings:
        if f.code not in CODE_TO_TYPE:
            continue
        if _is_spurious(f.code, f.vars):
            continue
        if (
            profile is not None
            and f.code == "LOCATION_MISMATCH"
            and _location_matches_profile(f.vars.location, profile)
        ):
            continue
        if (
            profile is not None
            and f.code == "NO_AUTH"
            and _has_work_authorization(f.vars.country, profile, posting)
        ):
            continue
        f.type = CODE_TO_TYPE[f.code]
        f.severity = CODE_TO_SEVERITY[f.code]
        f.confidence = CODE_TO_CONFIDENCE[f.code]
        f.reason = render_reason(f.code, f.vars)

        if f.severity == "RED":
            if red_count >= MAX_RED_FINDINGS:
                continue
            red_count += 1

        kept.append(f)
        if len(kept) >= MAX_TOTAL_FINDINGS:
            break

    verdict.findings = kept
    has_red = any(f.severity == "RED" for f in kept)
    has_yellow = any(f.severity == "YELLOW" for f in kept)
    verdict.overall = "FILTER" if has_red else "PARTIAL" if has_yellow else "MATCH"
    return verdict


def _has_work_authorization(
    country: str | None,
    profile: Profile,
    posting: ExtractedJobPosting | None,
) -> bool:
    """True if the candidate is authorised to work in the named country.

    Rules:
      - Status of citizen / pr / visa-held → authorised, regardless of posting.
      - Status of sponsorship-needed → authorised UNLESS the posting
        explicitly denies sponsorship (sponsorshipOffered === False).
        Silence (None) means we can't tell; bias toward authorised to
        keep false-positive rate down.
      - No entry for the country → not authorised.
    """
    if not country:
        return False
    target = normalise_country(country)
    sponsorship_offered = (
        posting.workAuthorization.sponsorshipOffered if posting is not None else None
    )
    for w in profile.workAuthorization:
        if normalise_country(w.country) != target:
            continue
        if w.status in ("citizen", "pr", "visa-held"):
            return True
        if w.status == "sponsorship-needed":
            # Only blocked when the posting explicitly says "no".
            return sponsorship_offered is not False
    return False  # No entry for this country


def _is_spurious(code: FindingCode, vars: FindingVars) -> bool:
    """Drop findings that obviously violate our rules.

    The LLM occasionally fires GAP findings at equality, or emits empty
    skill lists. These are quick local checks the LLM should already do
    but doesn't reliably.
    """
    if code == "YOE_GAP":
        if vars.required is not None and vars.candidate is not None:
            if vars.required <= vars.candidate:
                return True
    if code == "EDUCATION_GAP":
        rank_required = _degree_rank(vars.required_degree)
        rank_candidate = _degree_rank(vars.candidate_degree)
        # Only fire when required is STRICTLY higher than candidate.
        if rank_required >= 0 and rank_candidate >= 0 and rank_required <= rank_candidate:
            return True
    if code == "MISSING_SKILLS":
        if not (vars.required_skills or vars.preferred_skills):
            return True
    if code == "SALARY_GAP":
        if vars.posting_max is not None and vars.profile_expected is not None:
            if vars.posting_max >= vars.profile_expected:
                return True
    return False


def _location_matches_profile(posting_location: str | None, profile: Profile) -> bool:
    """True if the posting's named location matches the candidate's profile.

    Splits the location string on commas/semicolons and checks each token
    against the candidate's cities and countries with alias normalisation.
    """
    if not posting_location:
        return False
    profile_cities = {
        normalise_city(p.city) for p in profile.locations if p.city
    }
    profile_countries = {
        normalise_country(p.country) for p in profile.locations if p.country
    }
    for token in re.split(r"[,;/]+", posting_location):
        t = token.strip()
        if not t:
            continue
        if normalise_city(t) in profile_cities:
            return True
        if normalise_country(t) in profile_countries:
            return True
    return False


__all__ = [
    "CITY_ALIASES",
    "CODE_TO_CONFIDENCE",
    "CODE_TO_SEVERITY",
    "CODE_TO_TYPE",
    "COUNTRY_ALIASES",
    "MAX_RED_FINDINGS",
    "MAX_TOTAL_FINDINGS",
    "finalize_verdict",
    "normalise_city",
    "normalise_country",
    "render_reason",
]
