"""Job Filter Check backend.

Owns the analysis side of the system:
- Comparison engine (profile vs extracted posting -> verdict)
- LLM extraction (Tier 2 — for unsupported sites)
- Site extractor post-processing (Tier 1 payloads -> normalised posting)

Profile + history storage lives in the extension (chrome.storage.local),
not here.
"""

__version__ = "0.0.1"
