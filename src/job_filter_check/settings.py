"""Runtime configuration.

Most values come from env vars prefixed `JFC_`. The API key is special:
we read it from the conventional names `GEMINI_API_KEY` or
`GOOGLE_API_KEY` (no prefix) so standard tooling picks it up.
"""

from __future__ import annotations

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JFC_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    host: str = "127.0.0.1"
    port: int = 8765
    log_level: str = "info"

    cors_allowed_origin_regex: str = r"chrome-extension://.*|http://localhost(:\d+)?"

    # Default model. flash-lite is the smallest 2.5 — cheapest tokens and
    # the lowest internal "thinking" overhead in the 2.5 family. Free-tier
    # quotas vary by model on the Gemini API; this one is broadly available.
    # Override via JFC_GEMINI_MODEL=... when you want to A/B another model.
    gemini_model: str = "gemini-2.5-flash-lite"
    mock_llm: bool = False
    max_page_chars: int = 30000

    # Hard caps on Gemini output tokens. Extract is a structured posting with
    # potentially long skills/education lists. Analyze is at most 3+3
    # findings, each a short reason string.
    max_output_tokens_extract: int = 1500
    max_output_tokens_analyze: int = 800

    # Free-tier quota per device UUID. Set to 100 for testing; will drop
    # to 5 for production launch.
    free_tier_limit: int = 100

    # SQLite database path (devices, events).
    db_path: str = "./jfc.db"

    # Google OAuth Client ID — the audience that signed-in tokens must
    # match. Set via env when you create the OAuth client in Google Cloud.
    google_oauth_client_id: str = ""

    # Session lifetime. Sliding refresh = each request bumps expires_at.
    session_ttl_days: int = 30

    # Premium tier monthly quota. Mirror of free_tier_limit but applied
    # against the user's monthly_count instead of the device counter.
    premium_monthly_limit: int = 200

    # Until Stripe/Paddle is wired, signed-in users get auto-promoted to
    # premium so we can test the full quota flow. Flip to false once
    # Paddle is integrated so new signups stay free until they pay.
    auto_promote_on_signup: bool = False

    # Dodo Payments billing — these come from the Dodo dashboard
    # (Settings → Developer / API Keys, Settings → Webhooks).
    # Dodo uses hosted checkout: extension opens the URL we return; no
    # client-side SDK needed.
    dodo_api_key: str = ""                 # Server-side secret key
    dodo_webhook_secret: str = ""          # Standard-webhooks signing secret
    dodo_environment: str = "test"         # "test" or "live"
    # In Dodo each subscription plan is its own Product. Two products,
    # one monthly + one annual.
    dodo_product_id_monthly: str = ""
    dodo_product_id_annual: str = ""
    # Where Dodo redirects the customer after successful checkout.
    # For dev we point at a small page hosted by the backend; for prod
    # we'd swap to a marketing site URL.
    dodo_return_url: str = "http://127.0.0.1:8765/billing/thanks"

    # Read from GEMINI_API_KEY *or* GOOGLE_API_KEY (no JFC_ prefix).
    # The alias overrides the class-level env_prefix for this one field.
    gemini_api_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    )

    @property
    def effective_mock_llm(self) -> bool:
        return self.mock_llm or not self.gemini_api_key


def get_settings() -> Settings:
    return Settings()
