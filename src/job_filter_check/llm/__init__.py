"""LLM gateway — Gemini calls + mock-mode fallback.

The rest of the backend talks to this module via the two public functions
`extract_posting` and `analyze_match`. Whether a real Gemini call is made
or a deterministic stub runs is decided here, based on settings.
"""

from .client import analyze_match, extract_posting

__all__ = ["analyze_match", "extract_posting"]
