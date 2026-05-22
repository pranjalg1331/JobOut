"""FastAPI application entry point.

Endpoints
---------
GET /            service info
GET /health      health check (no LLM)
POST /extract    raw page content → ExtractedJobPosting (LLM)
POST /analyze    posting + full profile → Verdict (LLM, top 3 / bucket)

Every request gets a trace_id (echoed back as X-Trace-Id). The same id is
stamped into every log line for that request, so a single trace can be
grepped across extract → LLM → analyze.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from contextlib import asynccontextmanager
from datetime import timezone

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from .auth import (
    create_session,
    link_device_to_user,
    revoke_session,
    upsert_user_from_claims,
    user_for_bearer_token,
    verify_google_access_token,
)
from .billing import (
    cancel_subscription_for_user,
    create_checkout_for_user,
    handle_webhook_event,
    verify_dodo_signature,
)
from .db import init_db, log_event
from .llm import analyze_match, extract_posting
from .logging_config import configure_logging, get_logger, new_trace_id, trace_id_var
from .models import ExtractedJobPosting, Profile, TokenUsage, Verdict
from .quota import consume_one, consume_one_for_user, status_for, status_for_user
from .settings import get_settings

log = get_logger("http")


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class ExtractRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    url: str = Field(..., description="The page URL")
    title: str | None = Field(None, description="The page <title> if known")
    text: str = Field(..., description="Main text content of the page")


class AnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    posting: ExtractedJobPosting
    profile: Profile


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    plan: str = Field(
        ...,
        description="One of 'monthly' or 'annual' — maps to a Paddle price ID.",
    )


class GoogleAuthRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    access_token: str = Field(
        ...,
        description="Google OAuth access token from chrome.identity.getAuthToken",
    )
    device_uuid: str | None = Field(
        default=None,
        description=(
            "If provided, links this device to the resulting user and "
            "backfills the device's prior events."
        ),
    )


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    init_db()
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title="Job Filter Check — Backend",
        version=__version__,
        description=(
            "Local analysis service. Runs on the user's machine; receives "
            "only job-posting text and the profile slice needed for the "
            "current analysis."
        ),
        lifespan=_lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=settings.cors_allowed_origin_regex,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*", "X-Trace-Id", "X-Device-Id"],
        expose_headers=[
            "X-Trace-Id",
            "X-Tokens-Prompt",
            "X-Tokens-Output",
            "X-Tokens-Total",
            "X-Tokens-Truncated",
            "X-Quota-Used",
            "X-Quota-Limit",
            "X-Quota-Remaining",
        ],
    )

    @app.middleware("http")
    async def add_trace_id(request: Request, call_next):
        trace_id = request.headers.get("x-trace-id") or new_trace_id()
        token = trace_id_var.set(trace_id)
        start = time.perf_counter()
        log.info(
            "← %s %s (client=%s, mock_llm=%s)",
            request.method,
            request.url.path,
            request.client.host if request.client else "-",
            settings.effective_mock_llm,
        )
        try:
            response: Response = await call_next(request)
            elapsed_ms = (time.perf_counter() - start) * 1000
            response.headers["X-Trace-Id"] = trace_id
            log.info(
                "→ %s %s %d (%.1fms)",
                request.method,
                request.url.path,
                response.status_code,
                elapsed_ms,
            )
            return response
        except Exception:
            log.exception("✗ unhandled exception")
            raise
        finally:
            trace_id_var.reset(token)

    # -- Routes ---------------------------------------------------------

    @app.get("/")
    def root() -> dict[str, str]:
        return {
            "service": "job-filter-check",
            "version": __version__,
            "docs": "/docs",
        }

    @app.get("/health")
    def health() -> dict[str, object]:
        s = get_settings()
        return {
            "status": "ok",
            "version": __version__,
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "mock_llm": s.effective_mock_llm,
            "model": s.gemini_model,
        }

    # ---- Auth ---------------------------------------------------------

    @app.post("/auth/google")
    def auth_google(req: GoogleAuthRequest) -> dict[str, object]:
        try:
            claims = verify_google_access_token(req.access_token)
        except ValueError as e:
            raise HTTPException(status_code=401, detail=str(e)) from e
        except RuntimeError as e:
            raise HTTPException(status_code=500, detail=str(e)) from e
        user = upsert_user_from_claims(claims)
        session = create_session(user.id)
        backfilled = 0
        if req.device_uuid:
            try:
                backfilled = link_device_to_user(req.device_uuid, user.id)
            except Exception as e:
                log.warning("link_device_to_user failed: %s", e)
        log.info(
            "auth/google: user_id=%d email=%s tier=%s backfilled_events=%d",
            user.id, user.email, user.tier, backfilled,
        )
        return {
            "ok": True,
            "session_token": session.token,
            "expires_at": session.expires_at,
            "user": {
                "id": user.id,
                "email": user.email,
                "name": user.name,
                "picture_url": user.picture_url,
                "tier": user.tier,
            },
            "backfilled_events": backfilled,
        }

    @app.post("/auth/logout")
    def auth_logout(
        authorization: str | None = Header(default=None),
    ) -> dict[str, bool]:
        token = _bearer_from_authz(authorization)
        if token:
            revoke_session(token)
        return {"ok": True}

    @app.get("/auth/me")
    def auth_me(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        token = _bearer_from_authz(authorization)
        user = user_for_bearer_token(token) if token else None
        if not user:
            return {"signed_in": False}
        return {
            "signed_in": True,
            "user": {
                "id": user.id,
                "email": user.email,
                "name": user.name,
                "picture_url": user.picture_url,
                "tier": user.tier,
                "monthly_count": user.monthly_count,
                "monthly_limit": get_settings().premium_monthly_limit,
            },
        }

    # ---- Billing ------------------------------------------------------

    @app.post("/billing/checkout")
    def billing_checkout(
        req: CheckoutRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        user = user_for_bearer_token(_bearer_from_authz(authorization))
        if not user:
            raise HTTPException(
                status_code=401, detail="Sign-in required to subscribe."
            )
        s = get_settings()
        if req.plan == "monthly":
            product_id = s.dodo_product_id_monthly
        elif req.plan == "annual":
            product_id = s.dodo_product_id_annual
        else:
            raise HTTPException(status_code=400, detail="plan must be 'monthly' or 'annual'.")
        if not product_id:
            raise HTTPException(
                status_code=500,
                detail=f"Dodo product for {req.plan!r} is not configured on the backend.",
            )
        try:
            session = create_checkout_for_user(
                user_id=user.id,
                email=user.email,
                name=user.name,
                product_id=product_id,
            )
        except Exception as e:
            log.exception("billing/checkout failed")
            raise HTTPException(status_code=502, detail=str(e)) from e
        log.info(
            "billing/checkout: user_id=%d plan=%s sub=%s",
            user.id, req.plan, session.subscription_id,
        )
        return {
            "ok": True,
            "checkout_url": session.payment_link,
            "subscription_id": session.subscription_id,
        }

    @app.post("/billing/cancel")
    def billing_cancel(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        user = user_for_bearer_token(_bearer_from_authz(authorization))
        if not user:
            raise HTTPException(status_code=401, detail="Sign-in required.")
        try:
            cancel_subscription_for_user(user.id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:
            log.exception("billing/cancel failed for user_id=%d", user.id)
            raise HTTPException(status_code=502, detail=str(e)) from e
        log.info("billing/cancel: user_id=%d canceled within 24h window", user.id)
        return {"ok": True}

    @app.post("/billing/webhook")
    async def billing_webhook(request: Request) -> dict[str, bool]:
        raw = await request.body()
        # Header keys are case-insensitive; build a lowercased map.
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        if not verify_dodo_signature(raw, hdrs):
            log.warning("billing/webhook: signature verification FAILED")
            raise HTTPException(status_code=400, detail="Invalid signature")
        try:
            import json
            event = json.loads(raw.decode("utf-8"))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
        try:
            handle_webhook_event(event)
        except Exception:
            log.exception("billing/webhook: handler raised")
            # Still 200 so Dodo doesn't retry on a bug we need to fix.
        return {"ok": True}

    @app.get("/billing/thanks")
    def billing_thanks() -> Response:
        """Simple thank-you page Polar redirects to after successful checkout.

        We can't redirect back to the popup directly (popups have no
        stable URL). The cleanest pattern: a small HTML page that tells
        the user to return to the popup; the next time the popup opens,
        /auth/me will report the new tier.
        """
        html = (
            "<!doctype html><meta charset='utf-8'>"
            "<title>You're in</title>"
            "<style>body{font:14px/1.5 -apple-system,system-ui,sans-serif;"
            "max-width:480px;margin:80px auto;padding:0 20px;color:#18181b}"
            "h1{font-size:22px;margin:0 0 8px}p{color:#52525b}</style>"
            "<h1>Subscription active 🎉</h1>"
            "<p>You can close this tab and head back to the extension. "
            "Open the popup again and you should see Premium · 0/200.</p>"
            "<p>If the popup still shows the upgrade card, hit the refresh "
            "icon on the extension card in chrome://extensions, then open "
            "it again.</p>"
        )
        return Response(content=html, media_type="text/html")

    @app.post("/quota/consume")
    def quota_consume(
        response: Response,
        x_device_id: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        if not x_device_id:
            raise HTTPException(status_code=400, detail="X-Device-Id header required.")
        user = user_for_bearer_token(_bearer_from_authz(authorization))
        if user and user.tier == "premium":
            result = consume_one_for_user(user.id, user.tier)
            actor = f"user={user.id}"
        else:
            result = consume_one(x_device_id)
            actor = f"device={x_device_id}"
        _stamp_quota_headers(response, result)
        log_event(
            x_device_id,
            "quota.consume",
            {
                "ok": result.ok,
                "used": result.used,
                "limit": result.limit,
                "scope": result.scope,
                "tier": result.tier,
            },
            occurred_at=datetime.now(tz=timezone.utc).isoformat(),
            user_id=user.id if user else None,
        )
        if not result.ok:
            log.info("quota: %s EXCEEDED used=%d/%d scope=%s",
                     actor, result.used, result.limit, result.scope)
            return {
                "ok": False,
                "used": result.used,
                "limit": result.limit,
                "remaining": 0,
                "scope": result.scope,
                "tier": result.tier,
                "error": _quota_error_message(result),
            }
        log.info("quota: %s consumed used=%d/%d scope=%s",
                 actor, result.used, result.limit, result.scope)
        return {
            "ok": True,
            "used": result.used,
            "limit": result.limit,
            "remaining": result.remaining,
            "scope": result.scope,
            "tier": result.tier,
        }

    @app.get("/quota/status")
    def quota_status(
        response: Response,
        x_device_id: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        if not x_device_id:
            raise HTTPException(status_code=400, detail="X-Device-Id header required.")
        user = user_for_bearer_token(_bearer_from_authz(authorization))
        if user and user.tier == "premium":
            result = status_for_user(user.id, user.tier)
        else:
            result = status_for(x_device_id)
        _stamp_quota_headers(response, result)
        return {
            "ok": result.ok,
            "used": result.used,
            "limit": result.limit,
            "remaining": result.remaining,
            "scope": result.scope,
            "tier": result.tier,
        }

    @app.post("/extract", response_model=ExtractedJobPosting)
    def extract(
        req: ExtractRequest,
        response: Response,
        x_device_id: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> ExtractedJobPosting:
        if not x_device_id:
            raise HTTPException(status_code=400, detail="X-Device-Id header required.")
        user = user_for_bearer_token(_bearer_from_authz(authorization))
        log.info(
            "extract: device=%s user_id=%s url=%s title=%r text_chars=%d",
            x_device_id,
            user.id if user else None,
            req.url,
            req.title,
            len(req.text or ""),
        )
        posting, usage = extract_posting(
            page_text=req.text, url=req.url, title=req.title
        )
        _stamp_token_headers(response, usage)
        log_event(
            x_device_id,
            "extract",
            {
                "tokens": usage.totalTokens if usage else None,
                "site": _domain_of(req.url),
            },
            occurred_at=datetime.now(tz=timezone.utc).isoformat(),
            user_id=user.id if user else None,
        )
        return posting

    @app.post("/analyze", response_model=Verdict)
    def analyze(
        req: AnalyzeRequest,
        response: Response,
        x_device_id: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> Verdict:
        if not x_device_id:
            raise HTTPException(status_code=400, detail="X-Device-Id header required.")
        user = user_for_bearer_token(_bearer_from_authz(authorization))
        log.info(
            "analyze: device=%s user_id=%s profile=%s (%s) vs posting=%r at %r",
            x_device_id,
            user.id if user else None,
            req.profile.id,
            req.profile.name,
            req.posting.title,
            req.posting.company,
        )
        verdict, usage = analyze_match(posting=req.posting, profile=req.profile)
        _stamp_token_headers(response, usage)
        log_event(
            x_device_id,
            "analyze",
            {
                "tokens": usage.totalTokens if usage else None,
                "overall": verdict.overall,
                "findings": len(verdict.findings),
            },
            occurred_at=datetime.now(tz=timezone.utc).isoformat(),
            user_id=user.id if user else None,
        )
        return verdict

    return app


def _stamp_quota_headers(response: Response, q) -> None:
    response.headers["X-Quota-Used"] = str(q.used)
    response.headers["X-Quota-Limit"] = str(q.limit)
    response.headers["X-Quota-Remaining"] = str(q.remaining)


def _bearer_from_authz(authorization: str | None) -> str | None:
    """Pull the token out of an `Authorization: Bearer <token>` header."""
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip() or None
    return None


def _quota_error_message(q) -> str:
    if q.scope == "user":
        return (
            f"You've used all {q.limit} analyses this month. "
            "Your quota resets at the start of your next billing period."
        )
    return (
        f"You have used all {q.limit} free analyses. "
        "Upgrade to keep going."
    )


def _domain_of(url: str) -> str:
    try:
        from urllib.parse import urlparse
        return urlparse(url).netloc.lower()
    except Exception:
        return ""


def _stamp_token_headers(response: Response, usage: TokenUsage | None) -> None:
    if usage is None:
        return
    response.headers["X-Tokens-Prompt"] = str(usage.promptTokens)
    response.headers["X-Tokens-Output"] = str(usage.outputTokens)
    response.headers["X-Tokens-Total"] = str(usage.totalTokens)
    response.headers["X-Tokens-Truncated"] = "1" if usage.truncated else "0"


app = create_app()
