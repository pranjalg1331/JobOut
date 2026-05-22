"""Dodo Payments integration.

Dodo is our Merchant of Record. Flow:
  1. User (signed in) clicks "Subscribe" in the extension.
  2. Extension calls POST /billing/checkout with {plan} ("monthly" or "annual").
  3. Backend creates a Dodo Subscription with the corresponding product,
     passes our user id as metadata, and gets back a `payment_link`
     (Dodo's hosted-checkout URL).
  4. Extension opens that URL in a new browser tab.
  5. User completes payment on Dodo's hosted page.
  6. Dodo redirects them to our `dodo_return_url`.
  7. Dodo sends webhooks to our /billing/webhook endpoint:
       - payment.succeeded               first payment confirmed
       - subscription.active             tier flips to premium
       - subscription.on_hold / .failed  problems
       - subscription.cancelled          user canceled
  8. Webhook handler verifies the Standard-Webhooks signature and
     updates the user's row in our DB.

Dodo handles PCI + global tax compliance as Merchant of Record.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from .db import get_conn
from .logging_config import get_logger
from .settings import get_settings

log = get_logger("billing")


# ---------------------------------------------------------------------------
# Dodo HTTP client
# ---------------------------------------------------------------------------


def _dodo_base_url() -> str:
    env = get_settings().dodo_environment.lower()
    if env in ("live", "production", "prod"):
        return "https://live.dodopayments.com"
    return "https://test.dodopayments.com"


def _dodo_request(method: str, path: str, json: dict | None = None) -> dict:
    settings = get_settings()
    if not settings.dodo_api_key:
        raise RuntimeError(
            "JFC_DODO_API_KEY is not set. Subscriptions are disabled "
            "until Dodo Payments is configured."
        )
    headers = {
        "Authorization": f"Bearer {settings.dodo_api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    url = f"{_dodo_base_url()}{path}"
    with httpx.Client(timeout=15.0) as client:
        resp = client.request(method, url, headers=headers, json=json)
    if resp.status_code >= 400:
        raise RuntimeError(
            f"Dodo {method} {path} -> {resp.status_code}: {resp.text[:400]}"
        )
    return resp.json() if resp.content else {}


# ---------------------------------------------------------------------------
# Checkout creation
# ---------------------------------------------------------------------------


@dataclass
class CheckoutSession:
    payment_link: str
    subscription_id: str | None
    customer_id: str | None


def create_checkout_for_user(
    *,
    user_id: int,
    email: str,
    name: str | None,
    product_id: str,
) -> CheckoutSession:
    """Create a Dodo Subscription + checkout link.

    Returns the hosted-checkout URL. The extension just opens it in a
    new tab — no client-side SDK needed.
    """
    settings = get_settings()
    body: dict[str, Any] = {
        "product_id": product_id,
        "quantity": 1,
        "customer": {
            "email": email,
            **({"name": name} if name else {}),
        },
        # Required by Dodo API. Only country is mandatory; city/state/street/
        # zipcode are optional and will be collected on Dodo's hosted checkout.
        "billing": {"country": "IN"},
        # Whenever Dodo redirects after checkout completes.
        "return_url": settings.dodo_return_url,
        # Carry our internal user id so the webhook handler can always
        # find the user even if customer linking lags.
        "metadata": {"user_id": str(user_id)},
        # We want Dodo to host the checkout page and return a link to
        # open; the extension opens that link in a new tab.
        "payment_link": True,
    }
    resp = _dodo_request("POST", "/subscriptions", json=body)
    payment_link = resp.get("payment_link") or resp.get("url")
    if not payment_link:
        raise RuntimeError(
            f"Dodo subscription created but no payment_link in response: {resp}"
        )
    return CheckoutSession(
        payment_link=payment_link,
        subscription_id=resp.get("subscription_id") or resp.get("id"),
        customer_id=(resp.get("customer") or {}).get("customer_id")
        or resp.get("customer_id"),
    )


# ---------------------------------------------------------------------------
# Webhook signature verification (Standard Webhooks spec — same as Polar/Svix)
# ---------------------------------------------------------------------------


def verify_dodo_signature(
    raw_body: bytes,
    headers: dict,
    *,
    max_age_seconds: int = 5 * 60,
) -> bool:
    """Verify a Dodo webhook signature.

    Dodo uses the Standard Webhooks spec (powered by Svix):
      - `webhook-id`        unique event id
      - `webhook-timestamp` unix seconds
      - `webhook-signature` `v1,<base64-of-hmac-sha256>` (may have multiple sigs)

    HMAC payload: `{webhook-id}.{webhook-timestamp}.{body}`
    Key: the webhook signing secret (after stripping the `whsec_` prefix
    and base64-decoding).
    """
    settings = get_settings()
    secret = settings.dodo_webhook_secret
    if not secret:
        log.warning("dodo webhook: DODO_WEBHOOK_SECRET not configured")
        return False

    msg_id = headers.get("webhook-id", "")
    timestamp = headers.get("webhook-timestamp", "")
    sig_header = headers.get("webhook-signature", "")
    if not msg_id or not timestamp or not sig_header:
        log.warning("dodo webhook: missing one of webhook-id/timestamp/signature headers")
        return False

    # Replay protection.
    try:
        if abs(int(time.time()) - int(timestamp)) > max_age_seconds:
            log.warning("dodo webhook: timestamp too far from now")
            return False
    except ValueError:
        return False

    # Decode secret.
    secret_raw = secret
    if secret_raw.startswith("whsec_"):
        secret_raw = secret_raw[len("whsec_"):]
    try:
        secret_bytes = base64.b64decode(secret_raw)
    except Exception:
        secret_bytes = secret_raw.encode("utf-8")

    payload = f"{msg_id}.{timestamp}.{raw_body.decode('utf-8')}".encode("utf-8")
    expected = base64.b64encode(
        hmac.new(secret_bytes, payload, hashlib.sha256).digest()
    ).decode("utf-8")

    # Header may carry multiple space-separated sigs of the form "v1,<b64>".
    for sig in sig_header.split(" "):
        parts = sig.split(",", 1)
        if len(parts) != 2:
            continue
        version, b64sig = parts
        if version != "v1":
            continue
        if hmac.compare_digest(expected, b64sig):
            return True
    return False


# ---------------------------------------------------------------------------
# Webhook event handlers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def handle_webhook_event(event: dict) -> None:
    """Dispatch a verified Dodo webhook event to the right handler.

    Dodo's event shape: {type: "...", data: {...}}.
    """
    event_type = event.get("type") or event.get("event_type") or ""
    data = event.get("data") or {}
    log.info("dodo webhook: %s", event_type)

    if event_type in ("subscription.active", "subscription.created"):
        _on_subscription_active(data)
    elif event_type == "subscription.renewed":
        _on_subscription_active(data)  # treat renewal like activation
    elif event_type in ("subscription.cancelled", "subscription.canceled"):
        _on_subscription_canceled(data)
    elif event_type in ("subscription.on_hold", "subscription.failed", "subscription.past_due"):
        _on_subscription_past_due(data)
    elif event_type == "payment.succeeded":
        # Logged for audit; subscription.active is what flips tier.
        log.debug("dodo webhook: payment.succeeded id=%s", data.get("payment_id"))
    else:
        log.debug("dodo webhook: unhandled event_type=%s", event_type)


def _find_user_id(data: dict) -> int | None:
    """Locate our user_id from a Dodo subscription/payment payload."""
    meta = data.get("metadata") or {}
    raw = meta.get("user_id")
    if raw:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    customer_id = (
        data.get("customer_id")
        or (data.get("customer") or {}).get("customer_id")
        or (data.get("customer") or {}).get("id")
    )
    if customer_id:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT id FROM users WHERE dodo_customer_id = ?",
                (customer_id,),
            ).fetchone()
            if row:
                return int(row["id"])
    return None


def _on_subscription_active(data: dict) -> None:
    user_id = _find_user_id(data)
    if not user_id:
        log.warning("dodo webhook: subscription event without resolvable user")
        return
    sub_id = data.get("subscription_id") or data.get("id")
    customer_id = (
        data.get("customer_id")
        or (data.get("customer") or {}).get("customer_id")
        or (data.get("customer") or {}).get("id")
    )
    period_end = (
        data.get("next_billing_date")
        or data.get("current_period_end")
        or data.get("next_billed_at")
    )
    product_id = data.get("product_id")
    settings = get_settings()
    plan = (
        "monthly" if product_id == settings.dodo_product_id_monthly
        else "annual" if product_id == settings.dodo_product_id_annual
        else None
    )
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET tier = 'premium', "
            "dodo_customer_id = COALESCE(dodo_customer_id, ?), "
            "dodo_subscription_id = ?, "
            "subscription_status = ?, "
            "subscription_current_period_end = ?, "
            "subscription_cancel_at = NULL, "
            "plan = COALESCE(?, plan), "
            "monthly_count = 0, period_start = ?, "
            "updated_at = ? "
            "WHERE id = ?",
            (
                customer_id, sub_id, "active", period_end, plan,
                _now_iso(), _now_iso(), user_id,
            ),
        )
    log.info(
        "dodo: user_id=%d activated plan=%s sub=%s cust=%s",
        user_id, plan, sub_id, customer_id,
    )


def _on_subscription_canceled(data: dict) -> None:
    user_id = _find_user_id(data)
    if not user_id:
        return
    # 3-day grace: tier stays premium until subscription_current_period_end
    # passes (quota.py will downgrade at quota-check time).
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET subscription_status = 'canceled', "
            "subscription_cancel_at = ?, updated_at = ? WHERE id = ?",
            (data.get("cancelled_at") or _now_iso(), _now_iso(), user_id),
        )
    log.info("dodo: user_id=%d subscription canceled", user_id)


def _on_subscription_past_due(data: dict) -> None:
    user_id = _find_user_id(data)
    if not user_id:
        return
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET subscription_status = 'past_due', "
            "updated_at = ? WHERE id = ?",
            (_now_iso(), user_id),
        )
    log.info("dodo: user_id=%d subscription past_due", user_id)


# ---------------------------------------------------------------------------
# User-initiated cancellation (24-hour window)
# ---------------------------------------------------------------------------

_CANCEL_WINDOW_SECONDS = 24 * 3600


def cancel_subscription_for_user(user_id: int) -> None:
    """Cancel the user's subscription if within 24 hours of activation.

    Raises ValueError for business-rule violations (no sub, window expired).
    Raises RuntimeError if the Dodo API call fails.
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT dodo_subscription_id, subscription_status, period_start "
            "FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()

    if not row or not row["dodo_subscription_id"]:
        raise ValueError("No active subscription found.")

    if row["subscription_status"] != "active":
        raise ValueError(
            f"Subscription is not active (status: {row['subscription_status']})."
        )

    period_start_raw = row["period_start"]
    if period_start_raw:
        started = datetime.fromisoformat(period_start_raw)
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(tz=timezone.utc) - started).total_seconds()
        if elapsed > _CANCEL_WINDOW_SECONDS:
            raise ValueError(
                "The 24-hour cancellation window has passed. "
                "Please contact support to cancel your subscription."
            )

    sub_id = row["dodo_subscription_id"]
    _dodo_request("PATCH", f"/subscriptions/{sub_id}", json={"status": "cancelled"})

    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET subscription_status = 'canceled', "
            "tier = 'free', subscription_cancel_at = ?, updated_at = ? "
            "WHERE id = ?",
            (_now_iso(), _now_iso(), user_id),
        )
    log.info("dodo: user_id=%d canceled within 24h window sub=%s", user_id, sub_id)
