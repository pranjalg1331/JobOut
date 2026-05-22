"""End-to-end probe of the real Gemini path.

Usage (from backend/):
    source .venv/bin/activate
    python scripts/probe_gemini.py

Reads the key from backend/.env via pydantic-settings, calls extract +
analyze against a small fake posting, and prints what came back. Costs
roughly half a cent.

If this script runs cleanly, the popup will too.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone

from job_filter_check.llm import analyze_match, extract_posting
from job_filter_check.models import Profile, ProfileLocation, WorkAuthorization
from job_filter_check.settings import get_settings

SAMPLE_PAGE = """
Senior Software Engineer — Full Stack
Acme Corp · Bangalore, India (hybrid)

About the role
We are looking for a Senior Software Engineer to join our platform team.
8+ years of full-stack experience required. You will work with TypeScript,
React, Node.js, PostgreSQL, and AWS.

Required skills: TypeScript, React, Node.js, PostgreSQL.
Nice to have: Kubernetes, Kafka.

Bachelor's degree in Computer Science or related field required.

We do not offer visa sponsorship; you must have authorization to work in
India.
"""


def main() -> int:
    s = get_settings()
    print(f"Settings: mock_llm={s.effective_mock_llm}, model={s.gemini_model}, "
          f"key_present={bool(s.gemini_api_key)}")
    if s.effective_mock_llm:
        print("ERROR: still in mock mode — no key. Check backend/.env")
        return 1

    # 1. Extract
    print("\n--- /extract ---")
    t0 = time.perf_counter()
    posting, extract_usage = extract_posting(
        page_text=SAMPLE_PAGE,
        url="https://example.com/careers/senior-swe",
        title="Senior Software Engineer at Acme",
    )
    print(f"  took {(time.perf_counter() - t0) * 1000:.0f}ms")
    print(f"  title:    {posting.title!r}")
    print(f"  company:  {posting.company!r}")
    print(f"  location: {posting.location.type} cities={posting.location.cities} "
          f"countries={posting.location.countries}")
    print(f"  minYears: {posting.experience.minYears}")
    print(f"  skills (required): {posting.skills.required}")
    print(f"  workAuth: required={posting.workAuthorization.required} "
          f"sponsorship={posting.workAuthorization.sponsorshipOffered}")
    print(f"  source:   {posting.source.site}")
    if extract_usage:
        print(f"  tokens:   prompt={extract_usage.promptTokens} "
              f"output={extract_usage.outputTokens} "
              f"total={extract_usage.totalTokens} "
              f"truncated={extract_usage.truncated}")

    # 2. Analyze against a sample profile
    print("\n--- /analyze ---")
    now = datetime(2026, 5, 13, tzinfo=timezone.utc)
    profile = Profile(
        id="probe-profile",
        name="Bangalore SWE, 6 YOE",
        locations=[ProfileLocation(city="Bangalore", country="India", willingToRelocate=False)],
        workAuthorization=[WorkAuthorization(country="India", status="citizen")],
        totalYearsExperience=6,
        createdAt=now,
        updatedAt=now,
    )
    t0 = time.perf_counter()
    verdict, analyze_usage = analyze_match(posting=posting, profile=profile)
    print(f"  took {(time.perf_counter() - t0) * 1000:.0f}ms")
    print(f"  overall:  {verdict.overall}")
    if analyze_usage:
        print(f"  tokens:   prompt={analyze_usage.promptTokens} "
              f"output={analyze_usage.outputTokens} "
              f"total={analyze_usage.totalTokens} "
              f"truncated={analyze_usage.truncated}")
    print(f"  findings: {len(verdict.findings)}")
    for f in verdict.findings:
        print(f"    - [{f.severity}] {f.code} ({f.type}): {f.reason}")
        print(f"        vars: {f.vars.model_dump(exclude_none=True)}")

    print("\nROUND-TRIP OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
