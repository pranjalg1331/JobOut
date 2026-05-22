"""Comparison engine — profile vs extracted job posting -> verdict.

Deterministic. No LLM involvement. Each filter runs independently and
contributes a Mismatch, Match, or nothing (when the posting didn't say
enough to judge).
"""

from .engine import compare

__all__ = ["compare"]
