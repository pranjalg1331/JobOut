"""Free-tier quota for device UUIDs.

`consume` atomically increments a device's counter and tells the caller
whether they're still inside the limit. `status` is a read-only check.

Both upsert the device row on first sight so we also get an accurate
first_seen/last_seen for analytics.

For v1 testing this is the only auth — no accounts yet. The extension
generates a UUID on install, stores it in chrome.storage.local, and sends
it as `X-Device-Id` on every backend call.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .db import get_conn
from .settings import get_settings


@dataclass
class QuotaStatus:
    ok: bool
    used: int
    limit: int
    remaining: int
    # "device" for free-tier UUID counter; "user" for premium monthly counter.
    scope: str = "device"
    tier: str = "free"


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _upsert_device(conn, uuid: str) -> None:
    now = _now_iso()
    conn.execute(
        "INSERT INTO devices (uuid, first_seen, last_seen, analyses_used) "
        "VALUES (?, ?, ?, 0) "
        "ON CONFLICT(uuid) DO UPDATE SET last_seen = excluded.last_seen",
        (uuid, now, now),
    )


def status_for(uuid: str) -> QuotaStatus:
    """Return current device-counter usage without consuming."""
    limit = get_settings().free_tier_limit
    with get_conn() as conn:
        _upsert_device(conn, uuid)
        row = conn.execute(
            "SELECT analyses_used FROM devices WHERE uuid = ?",
            (uuid,),
        ).fetchone()
    used = int(row["analyses_used"]) if row else 0
    return QuotaStatus(
        ok=used < limit,
        used=used,
        limit=limit,
        remaining=max(0, limit - used),
        scope="device",
        tier="free",
    )


def status_for_user(user_id: int, tier: str) -> QuotaStatus:
    """Read-only status for the user's monthly counter.

    Premium users get the monthly limit. (A "free" signed-in user would
    fall through to device counter at the caller; this function is only
    called when tier is paid.)
    """
    limit = get_settings().premium_monthly_limit
    with get_conn() as conn:
        _maybe_reset_monthly(conn, user_id)
        row = conn.execute(
            "SELECT monthly_count FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    used = int(row["monthly_count"]) if row else 0
    return QuotaStatus(
        ok=used < limit,
        used=used,
        limit=limit,
        remaining=max(0, limit - used),
        scope="user",
        tier=tier,
    )


def consume_one(uuid: str) -> QuotaStatus:
    """Atomically increment the device's counter — UNLESS the device is
    already at or over the limit, in which case we return ok=false and
    leave the counter alone.

    `ok` means "this call consumed one" — true iff the UPDATE actually
    incremented. After hitting the limit, ok is false on every
    subsequent call.
    """
    limit = get_settings().free_tier_limit
    with get_conn() as conn:
        _upsert_device(conn, uuid)
        cursor = conn.execute(
            "UPDATE devices SET analyses_used = analyses_used + 1 "
            "WHERE uuid = ? AND analyses_used < ?",
            (uuid, limit),
        )
        incremented = cursor.rowcount > 0
        row = conn.execute(
            "SELECT analyses_used FROM devices WHERE uuid = ?",
            (uuid,),
        ).fetchone()
    used = int(row["analyses_used"]) if row else 0
    return QuotaStatus(
        ok=incremented,
        used=used,
        limit=limit,
        remaining=max(0, limit - used),
        scope="device",
        tier="free",
    )


def consume_one_for_user(user_id: int, tier: str) -> QuotaStatus:
    """Atomically increment the user's monthly counter. Resets to 0 first
    if the billing period has rolled over (period_start > 30 days old).

    Always returns scope='user'. Caller decides whether to route a free
    signed-in user through here or fall back to consume_one(device_uuid).
    """
    limit = get_settings().premium_monthly_limit
    with get_conn() as conn:
        _maybe_reset_monthly(conn, user_id)
        cursor = conn.execute(
            "UPDATE users SET monthly_count = monthly_count + 1 "
            "WHERE id = ? AND monthly_count < ?",
            (user_id, limit),
        )
        incremented = cursor.rowcount > 0
        row = conn.execute(
            "SELECT monthly_count FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    used = int(row["monthly_count"]) if row else 0
    return QuotaStatus(
        ok=incremented,
        used=used,
        limit=limit,
        remaining=max(0, limit - used),
        scope="user",
        tier=tier,
    )


def _maybe_reset_monthly(conn, user_id: int) -> None:
    """If the user's period_start is > 30 days old, reset monthly_count
    to 0 and start a new period. SQLite is fine doing this on-demand at
    quota-read time; no cron needed.
    """
    row = conn.execute(
        "SELECT period_start, monthly_count FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if not row:
        return
    try:
        period_start = datetime.fromisoformat(row["period_start"])
    except (TypeError, ValueError):
        return
    now = datetime.now(tz=timezone.utc)
    # Normalise period_start to UTC if naive.
    if period_start.tzinfo is None:
        period_start = period_start.replace(tzinfo=timezone.utc)
    if now - period_start >= timedelta(days=30):
        conn.execute(
            "UPDATE users SET monthly_count = 0, period_start = ? WHERE id = ?",
            (now.isoformat(), user_id),
        )
