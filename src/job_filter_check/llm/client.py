"""Gemini client + mock-mode fallback.

Two entry points:

- `extract_posting(page_text, url, title)` → (ExtractedJobPosting, TokenUsage)
- `analyze_match(posting, profile)`        → (Verdict, TokenUsage)

`TokenUsage` is None in mock mode (no Gemini call was made).

When `Settings.effective_mock_llm` is true (no API key set, or
JFC_MOCK_LLM=1), we don't call Gemini — we synthesise a plausible
ExtractedJobPosting using regex, and we hand off to the deterministic
comparison engine for the verdict.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from ..compare import compare
from ..logging_config import get_logger
from ..models import (
    ExtractedJobPosting,
    PostingExperience,
    PostingLocation,
    PostingSource,
    PostingWorkAuth,
    Profile,
    TokenUsage,
    Verdict,
)
from ..settings import get_settings
from ..templates import finalize_verdict
from .prompts import ANALYZE_SYSTEM_PROMPT, EXTRACT_SYSTEM_PROMPT

log = get_logger("llm")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract_posting(
    *, page_text: str, url: str, title: str | None = None
) -> tuple[ExtractedJobPosting, TokenUsage | None]:
    settings = get_settings()
    page_text = (page_text or "")[: settings.max_page_chars]

    if settings.effective_mock_llm:
        log.info(
            "extract: mock mode (no API key) — using regex stub. page_chars=%d url=%s",
            len(page_text),
            url,
        )
        return _mock_extract(page_text=page_text, url=url, title=title), None

    log.info(
        "extract: calling Gemini model=%s page_chars=%d url=%s max_out=%d",
        settings.gemini_model,
        len(page_text),
        url,
        settings.max_output_tokens_extract,
    )
    return _gemini_extract(
        page_text=page_text,
        url=url,
        title=title,
        model=settings.gemini_model,
        max_output_tokens=settings.max_output_tokens_extract,
    )


def analyze_match(
    *, posting: ExtractedJobPosting, profile: Profile
) -> tuple[Verdict, TokenUsage | None]:
    settings = get_settings()
    usage: TokenUsage | None = None

    if settings.effective_mock_llm:
        log.info(
            "analyze: mock mode — deterministic engine. profile=%s posting=%r@%r",
            profile.name,
            posting.title,
            posting.company,
        )
        verdict = compare(profile, posting)
    else:
        log.info(
            "analyze: calling Gemini model=%s profile=%s posting=%r@%r max_out=%d",
            settings.gemini_model,
            profile.name,
            posting.title,
            posting.company,
            settings.max_output_tokens_analyze,
        )
        verdict, usage = _gemini_analyze(
            posting=posting,
            profile=profile,
            model=settings.gemini_model,
            max_output_tokens=settings.max_output_tokens_analyze,
        )

    pre_cap_total = len(verdict.findings)
    capped = finalize_verdict(verdict, profile, posting)
    log.info(
        "analyze: findings overall=%s pre_cap=%d post_cap=%d (red=%d yellow=%d)",
        capped.overall,
        pre_cap_total,
        len(capped.findings),
        sum(1 for f in capped.findings if f.severity == "RED"),
        sum(1 for f in capped.findings if f.severity == "YELLOW"),
    )
    return capped, usage


# ---------------------------------------------------------------------------
# Gemini path
# ---------------------------------------------------------------------------


def _gemini_extract(
    *,
    page_text: str,
    url: str,
    title: str | None,
    model: str,
    max_output_tokens: int,
) -> tuple[ExtractedJobPosting, TokenUsage | None]:
    from google.genai import types as gtypes

    client = _gemini_client()

    user_content = (
        f"URL: {url}\n"
        f"Page title: {title or '(unknown)'}\n"
        f"---\n"
        f"{page_text}"
    )

    response = client.models.generate_content(
        model=model,
        contents=user_content,
        config=gtypes.GenerateContentConfig(
            system_instruction=EXTRACT_SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=_gemini_schema(ExtractedJobPosting),
            temperature=0.1,
            max_output_tokens=max_output_tokens,
        ),
    )

    truncated = _is_truncated(response)
    usage = TokenUsage.from_gemini(response, truncated=truncated)
    log.info(
        "extract: tokens prompt=%d output=%d total=%d truncated=%s",
        usage.promptTokens,
        usage.outputTokens,
        usage.totalTokens,
        usage.truncated,
    )

    raw_text = getattr(response, "text", None)
    parsed: ExtractedJobPosting | None = None
    if raw_text:
        try:
            parsed = ExtractedJobPosting.model_validate_json(raw_text)
        except Exception as e:
            log.warning("extract: Pydantic validation failed: %s", e)
    if parsed is None:
        if truncated:
            log.warning(
                "extract: response was truncated at max_output_tokens=%d — "
                "JSON likely incomplete. Increase JFC_MAX_OUTPUT_TOKENS_EXTRACT.",
                max_output_tokens,
            )
        log.warning("extract: Gemini returned no usable schema; falling back to mock")
        log.debug("extract: raw response text=%r", raw_text)
        return _mock_extract(page_text=page_text, url=url, title=title), usage

    parsed.source = PostingSource(
        url=url, site="llm", extractor="tier2", confidence=0.8
    )
    log.info(
        "extract: ok title=%r company=%r location=%s minYears=%s skills_req=%d",
        parsed.title,
        parsed.company,
        parsed.location.type,
        parsed.experience.minYears,
        len(parsed.skills.required),
    )
    log.debug("extract: full posting=%s", parsed.model_dump_json())
    return parsed, usage


def _gemini_analyze(
    *,
    posting: ExtractedJobPosting,
    profile: Profile,
    model: str,
    max_output_tokens: int,
) -> tuple[Verdict, TokenUsage | None]:
    from google.genai import types as gtypes

    client = _gemini_client()
    user_content = (
        "Candidate profile (JSON):\n"
        f"{profile.model_dump_json(exclude_none=True)}\n\n"
        "Job posting (JSON):\n"
        f"{posting.model_dump_json(exclude_none=True)}"
    )

    response = client.models.generate_content(
        model=model,
        contents=user_content,
        config=gtypes.GenerateContentConfig(
            system_instruction=ANALYZE_SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=_gemini_schema(Verdict),
            temperature=0.2,
            max_output_tokens=max_output_tokens,
        ),
    )

    truncated = _is_truncated(response)
    usage = TokenUsage.from_gemini(response, truncated=truncated)
    log.info(
        "analyze: tokens prompt=%d output=%d total=%d truncated=%s",
        usage.promptTokens,
        usage.outputTokens,
        usage.totalTokens,
        usage.truncated,
    )

    raw_text = getattr(response, "text", None)
    parsed: Verdict | None = None
    if raw_text:
        try:
            parsed = Verdict.model_validate_json(raw_text)
        except Exception as e:
            log.warning("analyze: Pydantic validation failed: %s", e)
    if parsed is None:
        if truncated:
            log.warning(
                "analyze: response was truncated at max_output_tokens=%d — "
                "JSON likely incomplete. Increase JFC_MAX_OUTPUT_TOKENS_ANALYZE.",
                max_output_tokens,
            )
        log.warning("analyze: Gemini returned no usable verdict; using deterministic")
        log.debug("analyze: raw response text=%r", raw_text)
        # `compare` already calls finalize_verdict internally with the profile.
        return compare(profile, posting), usage
    parsed.generatedAt = datetime.now(tz=timezone.utc)
    log.info(
        "analyze: ok overall=%s findings=%d",
        parsed.overall,
        len(parsed.findings),
    )
    return parsed, usage


def _is_truncated(response) -> bool:
    """Detect whether the model hit max_output_tokens.

    Gemini sets finish_reason on each candidate. MAX_TOKENS means we cut
    off the response — the JSON will likely be incomplete.
    """
    try:
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return False
        reason = getattr(candidates[0], "finish_reason", None)
        if reason is None:
            return False
        return str(reason).upper().endswith("MAX_TOKENS")
    except Exception:
        return False


_client_cache: object | None = None
_schema_cache: dict[type, dict] = {}


def _gemini_schema(model_cls: type) -> dict:
    """Produce a JSON schema for a Pydantic model that Gemini will accept.

    Gemini's structured-output mode rejects schemas containing "default" keys
    and is finicky about $ref / $defs, so we inline references and strip
    every "default" recursively. Result is cached per model_cls.
    """
    cached = _schema_cache.get(model_cls)
    if cached is not None:
        return cached

    schema = model_cls.model_json_schema()
    schema = _inline_refs(schema)
    # Strip ONLY `default` — that's what Gemini rejects. Do NOT strip "title":
    # Pydantic uses "title" both as schema-node metadata AND as a property name
    # for any model field literally called "title", so stripping kills the
    # property and breaks `required`.
    schema = _strip_keys(schema, {"default"})
    _schema_cache[model_cls] = schema
    return schema


def _inline_refs(schema: dict) -> dict:
    defs = schema.pop("$defs", {}) or schema.pop("definitions", {})

    def resolve(node):
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].rsplit("/", 1)[-1]
                target = defs.get(name, {})
                return resolve(target)
            return {k: resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return resolve(schema)


def _strip_keys(obj, keys: set[str]):
    if isinstance(obj, dict):
        return {k: _strip_keys(v, keys) for k, v in obj.items() if k not in keys}
    if isinstance(obj, list):
        return [_strip_keys(v, keys) for v in obj]
    return obj


def _gemini_client():
    global _client_cache
    if _client_cache is not None:
        return _client_cache
    from google import genai

    api_key = get_settings().gemini_api_key
    if not api_key:  # should not reach here, but guard anyway
        raise RuntimeError("GEMINI_API_KEY (or GOOGLE_API_KEY) is not set.")
    _client_cache = genai.Client(api_key=api_key)
    return _client_cache


# ---------------------------------------------------------------------------
# Mock path
# ---------------------------------------------------------------------------


def _mock_extract(
    *, page_text: str, url: str, title: str | None
) -> ExtractedJobPosting:
    """Cheap regex-based extractor used when no API key is available.

    The output is intentionally minimal — we only set fields we can read
    cheaply from text. Everything else stays default/empty so the engine
    treats those dimensions as "no decision".
    """
    text = page_text.lower()
    is_remote = bool(re.search(r"\bremote\b", text)) and not re.search(
        r"no\s+remote", text
    )
    is_hybrid = bool(re.search(r"\bhybrid\b", text))

    yoe_match = re.search(r"(\d+)\s*\+\s*years?", text) or re.search(
        r"minimum\s+of\s+(\d+)\s*years?", text
    )
    min_years = float(yoe_match.group(1)) if yoe_match else None

    has_sponsorship_signal = bool(
        re.search(r"visa|sponsor|authoriz|right\s+to\s+work", text)
    )
    no_sponsorship = bool(
        re.search(
            r"no\s+(visa\s+)?sponsorship"
            r"|cannot\s+sponsor"
            r"|do(es)?\s*not\s+(offer|provide)\s+(visa\s+)?sponsor"
            r"|unable\s+to\s+sponsor"
            r"|sponsorship\s+(is\s+)?not\s+(available|offered|provided)",
            text,
        )
    )

    return ExtractedJobPosting(
        title=title or _guess_title(page_text) or "Untitled role",
        company=_guess_company_from_url(url) or "Unknown company",
        location=PostingLocation(
            type="remote" if is_remote else "hybrid" if is_hybrid else "onsite",
        ),
        workAuthorization=PostingWorkAuth(
            required=has_sponsorship_signal,
            sponsorshipOffered=False if no_sponsorship else None,
        ),
        experience=PostingExperience(minYears=min_years, required=min_years is not None),
        source=PostingSource(
            url=url, site="mock", extractor="tier2", confidence=0.4
        ),
    )


def _guess_title(page_text: str) -> str | None:
    # First non-empty line as a weak fallback.
    for line in page_text.splitlines():
        clean = line.strip()
        if 3 < len(clean) < 200:
            return clean
    return None


def _guess_company_from_url(url: str) -> str | None:
    m = re.match(r"https?://(?:www\.)?([^./]+)", url)
    return m.group(1).replace("-", " ").title() if m else None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cap_findings(verdict: Verdict) -> Verdict:
    """Ensure the verdict has at most _MAX_FINDINGS_PER_BUCKET in each list."""
    verdict.hardMismatches = verdict.hardMismatches[:_MAX_FINDINGS_PER_BUCKET]
    verdict.softMismatches = verdict.softMismatches[:_MAX_FINDINGS_PER_BUCKET]
    return verdict
