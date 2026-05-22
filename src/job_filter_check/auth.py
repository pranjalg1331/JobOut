"""Google OAuth + session management.

Flow:
  1. Extension calls chrome.identity.getAuthToken({interactive: true})
     and receives a Google access token.
  2. Extension POSTs that access token to /auth/google.
  3. We verify the token in two steps:
        (a) hit Google's tokeninfo endpoint to confirm the token's
            `aud` matches our OAuth client_id (defends against replay
            of tokens minted for some other app),
        (b) hit Google's userinfo endpoint to fetch sub/email/name.
  4. Upsert the user (keyed on google_sub).
  5. Issue our own opaque session token, return it.
  6. Extension stores the session token and sends it as
     `Authorization: Bearer <token>` on every subsequent request.

Access tokens are short-lived (1h) and we never store them — we issue
our own session token immediately.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from .db import get_conn
from .settings import get_settings

TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"


@dataclass
class User:
    id: int
    google_sub: str
    email: str
    name: str | None
    picture_url: str | None
    tier: str  # "free" | "premium"
    monthly_count: int
    period_start: str
    created_at: str


@dataclass
class Session:
    token: str
    user_id: int
    expires_at: str


# ---------------------------------------------------------------------------
# Google ID-token verification
# ---------------------------------------------------------------------------


def verify_google_access_token(access_token: str) -> dict:
    """Verify a Google access token and return the user's info dict.

    Two-step:
      1. tokeninfo confirms the token's `aud` is our OAuth client.
      2. userinfo returns sub / email / name / picture / email_verified.

    Returns dict with keys: sub, email, email_verified, name, picture.
    Raises ValueError on any failure.
    """
    settings = get_settings()
    if not settings.google_oauth_client_id:
        raise RuntimeError(
            "JFC_GOOGLE_OAUTH_CLIENT_ID is not set. Sign-in is disabled "
            "until the OAuth client is configured."
        )
    with httpx.Client(timeout=10.0) as client:
        ti_resp = client.get(TOKENINFO_URL, params={"access_token": access_token})
        if ti_resp.status_code != 200:
            raise ValueError(
                f"Google tokeninfo rejected the token ({ti_resp.status_code})"
            )
        ti = ti_resp.json()
        token_aud = ti.get("aud") or ti.get("azp")
        if token_aud != settings.google_oauth_client_id:
            raise ValueError(
                f"Token audience mismatch: got {token_aud!r}, "
                f"expected {settings.google_oauth_client_id!r}"
            )

        ui_resp = client.get(
            USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if ui_resp.status_code != 200:
            raise ValueError(
                f"Google userinfo returned {ui_resp.status_code}: {ui_resp.text[:200]}"
            )
        ui = ui_resp.json()
    if not ui.get("sub") or not ui.get("email"):
        raise ValueError("Google userinfo missing sub or email")
    if ui.get("email_verified") is False:
        raise ValueError("Google email is not verified")
    return ui


# ---------------------------------------------------------------------------
# User upsert + session issuance
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _row_to_user(row) -> User:
    return User(
        id=int(row["id"]),
        google_sub=row["google_sub"],
        email=row["email"],
        name=row["name"],
        picture_url=row["picture_url"],
        tier=row["tier"],
        monthly_count=int(row["monthly_count"]),
        period_start=row["period_start"],
        created_at=row["created_at"],
    )


def upsert_user_from_claims(claims: dict) -> User:
    """Find or create the user row from verified Google claims."""
    settings = get_settings()
    google_sub = claims["sub"]
    email = claims["email"]
    name = claims.get("name")
    picture = claims.get("picture")
    now = _now_iso()
    initial_tier = "premium" if settings.auto_promote_on_signup else "free"

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM users WHERE google_sub = ?",
            (google_sub,),
        ).fetchone()
        if existing:
            # Refresh display fields in case they changed in Google.
            conn.execute(
                "UPDATE users SET email = ?, name = ?, picture_url = ?, "
                "updated_at = ? WHERE id = ?",
                (email, name, picture, now, existing["id"]),
            )
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?", (existing["id"],)
            ).fetchone()
            return _row_to_user(row)

        # Brand-new user.
        cur = conn.execute(
            "INSERT INTO users (google_sub, email, name, picture_url, tier, "
            "monthly_count, period_start, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)",
            (google_sub, email, name, picture, initial_tier, now, now, now),
        )
        new_id = cur.lastrowid
        row = conn.execute(
            "SELECT * FROM users WHERE id = ?", (new_id,)
        ).fetchone()
        return _row_to_user(row)


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


def create_session(user_id: int) -> Session:
    settings = get_settings()
    token = secrets.token_urlsafe(48)  # ~256 bits of entropy
    now = datetime.now(tz=timezone.utc)
    expires = now + timedelta(days=settings.session_ttl_days)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO auth_sessions (token, user_id, created_at, "
            "expires_at, last_used_at, revoked) VALUES (?, ?, ?, ?, ?, 0)",
            (
                token,
                user_id,
                now.isoformat(),
                expires.isoformat(),
                now.isoformat(),
            ),
        )
    return Session(token=token, user_id=user_id, expires_at=expires.isoformat())


def revoke_session(token: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE auth_sessions SET revoked = 1 WHERE token = ?", (token,)
        )


def user_for_bearer_token(token: str | None) -> User | None:
    """Resolve a bearer token to a User, also doing the sliding refresh
    (each successful resolution bumps expires_at)."""
    if not token:
        return None
    settings = get_settings()
    now = datetime.now(tz=timezone.utc)
    new_expires = (now + timedelta(days=settings.session_ttl_days)).isoformat()
    now_iso = now.isoformat()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT s.token, s.user_id, s.expires_at, s.revoked, "
            "u.id AS uid, u.google_sub, u.email, u.name, u.picture_url, "
            "u.tier, u.monthly_count, u.period_start, u.created_at "
            "FROM auth_sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token = ?",
            (token,),
        ).fetchone()
        if not row:
            return None
        if int(row["revoked"]) == 1:
            return None
        if row["expires_at"] < now_iso:
            return None
        # Sliding refresh.
        conn.execute(
            "UPDATE auth_sessions SET last_used_at = ?, expires_at = ? "
            "WHERE token = ?",
            (now_iso, new_expires, token),
        )
    return User(
        id=int(row["uid"]),
        google_sub=row["google_sub"],
        email=row["email"],
        name=row["name"],
        picture_url=row["picture_url"],
        tier=row["tier"],
        monthly_count=int(row["monthly_count"]),
        period_start=row["period_start"],
        created_at=row["created_at"],
    )


# ---------------------------------------------------------------------------
# Device → user linking + event backfill
# ---------------------------------------------------------------------------


def link_device_to_user(device_uuid: str, user_id: int) -> int:
    """Point the device row at the user, AND backfill the device's prior
    events to the user. Returns the number of events backfilled.

    Idempotent — calling twice does nothing extra.
    """
    with get_conn() as conn:
        conn.execute(
            "UPDATE devices SET user_id = ? WHERE uuid = ? AND user_id IS NULL",
            (user_id, device_uuid),
        )
        cur = conn.execute(
            "UPDATE events SET user_id = ? "
            "WHERE device_uuid = ? AND user_id IS NULL",
            (user_id, device_uuid),
        )
        return cur.rowcount or 0
