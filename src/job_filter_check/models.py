"""Pydantic models that mirror the extension's TypeScript types.

The extension is the source of truth for the profile shape (it owns storage);
these models exist so the backend can validate / type incoming requests when
the extension asks for an analysis. Keep these in sync with
`extension/src/lib/types.ts`.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# -- Enums ------------------------------------------------------------------

WorkAuthStatus = Literal["citizen", "pr", "visa-held", "sponsorship-needed"]
EducationDegree = Literal[
    "high-school", "associate", "bachelor", "master", "phd", "bootcamp", "other"
]
SkillLevel = Literal["beginner", "intermediate", "advanced", "expert"]
LanguageProficiency = Literal["basic", "conversational", "fluent", "native"]
RemotePreference = Literal["remote-only", "remote-preferred", "hybrid", "onsite-ok"]
EmploymentType = Literal["full-time", "part-time", "contract", "internship", "freelance"]

# Weakest -> strongest. Used by the comparison engine for >= checks.
DEGREE_ORDER: list[EducationDegree] = [
    "high-school",
    "bootcamp",
    "associate",
    "bachelor",
    "master",
    "phd",
    "other",
]


def degree_rank(d: EducationDegree | None) -> int:
    if d is None or d == "other":
        return -1
    return DEGREE_ORDER.index(d)


# -- Base model -------------------------------------------------------------


class _Base(BaseModel):
    model_config = ConfigDict(
        extra="ignore",  # tolerate unknown fields from older/newer clients
        populate_by_name=True,
    )


# -- Sub-models -------------------------------------------------------------


class ProfileLocation(_Base):
    city: str
    country: str
    willingToRelocate: bool = False


class WorkAuthorization(_Base):
    country: str
    status: WorkAuthStatus
    visaName: str | None = None
    validUntil: date | None = None


class WorkExperience(_Base):
    company: str
    title: str
    industry: str | None = None
    startDate: str = ""  # YYYY-MM
    endDate: str | None = None
    description: str | None = None


class Education(_Base):
    degree: EducationDegree
    field: str
    institution: str
    yearCompleted: int | None = None


class Skill(_Base):
    name: str
    yearsOfExperience: float | None = None
    level: SkillLevel | None = None


class Language(_Base):
    name: str
    proficiency: LanguageProficiency


class Certification(_Base):
    name: str
    issuer: str | None = None
    yearObtained: int | None = None


class Compensation(_Base):
    current: float | None = None
    expected: float | None = None
    minimumAcceptable: float | None = None
    currency: str = "INR"


# -- Profile ----------------------------------------------------------------


class Profile(_Base):
    id: str
    name: str
    isSample: bool = False

    fullName: str | None = None
    headline: str | None = None
    industries: list[str] = Field(default_factory=list)
    targetRoles: list[str] = Field(default_factory=list)

    locations: list[ProfileLocation] = Field(default_factory=list)
    workAuthorization: list[WorkAuthorization] = Field(default_factory=list)

    totalYearsExperience: float = 0
    workHistory: list[WorkExperience] = Field(default_factory=list)

    education: list[Education] = Field(default_factory=list)
    hardSkills: list[Skill] = Field(default_factory=list)
    languages: list[Language] = Field(default_factory=list)
    certifications: list[Certification] = Field(default_factory=list)

    remotePreference: RemotePreference = "hybrid"
    employmentTypes: list[EmploymentType] = Field(default_factory=lambda: ["full-time"])
    noticePeriodDays: int | None = None
    earliestStartDate: date | None = None

    compensation: Compensation = Field(default_factory=Compensation)

    createdAt: datetime
    updatedAt: datetime


# -- Job posting (output of extractors, input to comparison engine) ---------


class PostingLocation(_Base):
    type: Literal["onsite", "hybrid", "remote"] = "onsite"
    cities: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)


class PostingWorkAuth(_Base):
    required: bool = False
    countries: list[str] = Field(default_factory=list)
    sponsorshipOffered: bool | None = None
    details: str | None = None


class PostingExperience(_Base):
    minYears: float | None = None
    maxYears: float | None = None
    required: bool = True


class PostingEducation(_Base):
    minDegree: EducationDegree | None = None
    fields: list[str] = Field(default_factory=list)
    required: bool = True


class PostingSkills(_Base):
    required: list[str] = Field(default_factory=list)
    preferred: list[str] = Field(default_factory=list)


class PostingCompensation(_Base):
    min: float | None = None
    max: float | None = None
    currency: str | None = None
    period: Literal["year", "month", "hour"] | None = None


class PostingSource(_Base):
    url: str
    site: str
    extractor: Literal["tier1", "tier2"]
    confidence: float = 1.0


class ExtractedJobPosting(_Base):
    title: str
    company: str
    location: PostingLocation = Field(default_factory=PostingLocation)
    workAuthorization: PostingWorkAuth = Field(default_factory=PostingWorkAuth)
    experience: PostingExperience = Field(default_factory=PostingExperience)
    education: PostingEducation = Field(default_factory=PostingEducation)
    skills: PostingSkills = Field(default_factory=PostingSkills)
    compensation: PostingCompensation | None = None
    employmentType: EmploymentType | None = None
    industries: list[str] = Field(default_factory=list)
    source: PostingSource


# -- Verdict (output of comparison engine, returned to extension) -----------


VerdictOverall = Literal["FILTER", "PARTIAL", "MATCH"]
Severity = Literal["RED", "YELLOW"]

# Dimension being evaluated. Order matters: this is the evaluation order
# from the prompt spec.
FindingType = Literal[
    "workAuthorization",
    "location",
    "remote",
    "experience",
    "salary",
    "requiredSkills",
    "preferredSkills",
    "education",
]

# Closed set of finding codes. The LLM may only emit one of these; backend
# rejects unknown codes. Each code maps deterministically to a type and a
# severity (see code_to_type / code_to_severity in templates.py).
FindingCode = Literal[
    "NO_AUTH",
    "LOCATION_MISMATCH",
    "REMOTE_MISMATCH",
    "YOE_GAP",
    "SALARY_GAP",
    "MISSING_SKILLS",
    "EDUCATION_GAP",
]


# Structured vars — one optional field per possible var across all codes.
# The LLM populates only those relevant to the code it just emitted; the
# others stay null. We tried an open `dict` but Gemini's schema dialect
# doesn't honor `additionalProperties`, so without explicit fields the
# model just emits empty objects.
class FindingVars(_Base):
    country: str | None = None
    location: str | None = None
    posting_mode: str | None = None  # "onsite" / "hybrid" — for REMOTE_MISMATCH
    required: float | None = None
    candidate: float | None = None
    # Skills come as TWO lists in a single MISSING_SKILLS finding so the
    # popup shows one line ("Missing — required: X, Y. Preferred: A, B.")
    # rather than two separate findings.
    required_skills: list[str] | None = None
    preferred_skills: list[str] | None = None
    posting_max: float | None = None
    profile_expected: float | None = None
    currency: str | None = None
    required_degree: str | None = None
    candidate_degree: str | None = None


class Finding(_Base):
    type: FindingType
    code: FindingCode
    severity: Severity
    vars: FindingVars = Field(default_factory=FindingVars)
    # Rendered by the backend from `code` + `vars` before responding. The
    # LLM never produces this string — that's the whole point.
    reason: str = ""
    # Backend-derived from the code (per-code defaults in templates.py).
    # The LLM does NOT supply this — keeps output tokens low.
    confidence: float = 0.9


class Verdict(_Base):
    overall: VerdictOverall
    findings: list[Finding] = Field(default_factory=list)
    generatedAt: datetime


# -- Token usage (returned alongside Gemini responses) ----------------------


class TokenUsage(BaseModel):
    promptTokens: int = 0
    outputTokens: int = 0
    totalTokens: int = 0
    thoughtsTokens: int = 0  # only for 2.5 thinking models
    truncated: bool = False  # true when Gemini hit max_output_tokens

    @classmethod
    def from_gemini(cls, response, *, truncated: bool) -> TokenUsage:
        meta = getattr(response, "usage_metadata", None)
        if meta is None:
            return cls(truncated=truncated)
        return cls(
            promptTokens=getattr(meta, "prompt_token_count", 0) or 0,
            outputTokens=getattr(meta, "candidates_token_count", 0) or 0,
            totalTokens=getattr(meta, "total_token_count", 0) or 0,
            thoughtsTokens=getattr(meta, "thoughts_token_count", 0) or 0,
            truncated=truncated,
        )
