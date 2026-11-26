"""Neuralwatt energy allowance for the desktop status bar.

Mounted at ``/api/plugins/neuralwatt-quota/`` (declared as ``api`` in
``dashboard/manifest.json``). The desktop half reaches the single endpoint
through ``ctx.rest('/quota')`` — the namespace is the boundary, so the API key
never leaves this process.

The quota data comes from the provider profile in
``$HERMES_HOME/plugins/model-providers/neuralwatt/`` (the same
``fetch_account_usage`` hook ``/usage`` calls), read off ``snapshot.raw`` — the
decoded provider body Hermes deliberately keeps for integrations that need
fields it does not normalize yet. That is what keeps the status-bar chip and
``/usage`` from ever disagreeing. If that plugin is absent, we fall back to a
direct ``GET /v1/quota``.

Daily free energy (a limited-time promo) is the one number the API does NOT
report: there is no free-energy field in ``/v1/quota`` and no endpoint for it
(checked against ``docs.neuralwatt.com/llms.txt``, ``openapi.yaml`` and a live
body). What the API does report is per-model consumed energy for a window, so
the used-today figure here is DERIVED from ``GET /v1/usage/by-model`` and
labelled as an estimate. See the block below ``PROMO`` for the basis.

Docs: https://portal.neuralwatt.com/docs/api/quota
      https://docs.neuralwatt.com/billing/daily-free-energy
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter

router = APIRouter()

DEFAULT_BASE_URL = "https://api.neuralwatt.com/v1"
KEY_ENV = "HERMES_CUSTOM_NEURALWATT_API_KEY"
ALT_KEY_ENV = "NEURALWATT_API_KEY"
REQUEST_TIMEOUT_S = 8.0

#: Upstream is near-real-time, but it rate-limits HARD: two `GET /v1/quota`
#: calls 0.2 s apart return 429 (measured). So the cache is the primary defence,
#: not just a burst collapser — the allowance moves by fractions of a percent
#: per turn, so a 60 s window is well inside the noise. Several surfaces opening
#: at once cost one upstream request; a refetch storm cannot reach the limiter.
CACHE_TTL_S = 60.0

#: Cool-off after a confirmed 429 (honours `Retry-After` when it is longer) …
BACKOFF_429_S = 90.0
#: … and after an unexplained miss, so a failing upstream is probed slowly
#: instead of once per poll.
BACKOFF_UNKNOWN_S = 30.0

_backoff_lock = threading.Lock()
_backoff_until = 0.0

#: Same host, same limiter: the quota call and the by-model call must never land
#: inside one second of each other, or the second one 429s (measured).
MIN_CALL_GAP_S = 1.1
_last_call_at = 0.0

# ---------------------------------------------------------------------------
# Daily free energy — a limited-time promo, DERIVED rather than reported.
#
# There is no free-energy field anywhere in the API: /v1/quota carries none,
# docs.neuralwatt.com/llms.txt lists no such endpoint, and openapi.yaml has no
# such schema (verified 2026-10-22). Only the portal dashboard shows the live
# balance, behind a browser session.
#
# What IS public: per-model consumed energy for a window, one call
# (GET /v1/usage/by-model). So:
#
#     free energy used today = Σ energy_kwh over today's (UTC) rows whose model
#     the promo covers, capped at the day's allowance.
#
# Basis, measured on this account 2026-10-22: 236.9 Wh consumed across 1151
# requests, 235.8 Wh of it on covered models (deepseek-v4.1-flash + glm-5.3-flash),
# and /v1/quota's charged subscription.kwh_used moved by 1.6 Wh — which is
# exactly the UNCOVERED consumption (clef-flash, a -speed lane, a canary row).
# Free energy therefore draws 1:1 against `energy_kwh` (not the charged basis),
# and the charged figure is whatever is left after the free allowance.
#
# What cannot be derived, and is carried here as configuration instead:
#   * the allowance per plan, and the +50 Wh email-subscriber bonus,
#   * the uncovered exception for `-speed` lanes (documented),
#   * the promo window and the covered model list — the docs say both can change
#     from one promo to the next, so this is a dated block, not a constant law.
# Set NEURALWATT_FREE_ENERGY_PROMO=off to hide the row without touching code.
# ---------------------------------------------------------------------------
PROMO_ENV = "NEURALWATT_FREE_ENERGY_PROMO"

PROMO = {
    "start": "2026-10-14T00:00:00+00:00",
    "end": "2026-12-31T00:00:00+00:00",
    "covered_models": ("deepseek-v4-flash", "deepseek-v4.1-flash", "glm-5.3-flash"),
    "allowance_wh": {"basic": 50.0, "standard": 100.0, "pro": 200.0, "max": 500.0},
    #: Pay-as-you-go accounts past $50 of credit purchases, and Enterprise.
    "default_allowance_wh": 100.0,
    #: Saturdays and Sundays (UTC) get 50% more than the table above.
    "weekend_multiplier": 1.5,
    "email_bonus_wh": 50.0,
    "docs": "https://docs.neuralwatt.com/billing/daily-free-energy",
}

#: By-model today is a much cheaper-moving number than the quota, and it costs a
#: second upstream call — so it gets its own, longer TTL.
FREE_TTL_S = 120.0

_free_lock = threading.Lock()
_free_cache: dict[str, Any] = {"day": None, "at": 0.0, "usage": None}

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "payload": None}


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _num(value: Any) -> Optional[float]:
    """A real finite number, or None. Rejects bools so callers can do arithmetic."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and abs(value) != float("inf") else None


def _base_url() -> str:
    return (_clean(os.environ.get("NEURALWATT_BASE_URL")) or DEFAULT_BASE_URL).rstrip("/")


def _api_key() -> str:
    return _clean(os.environ.get(KEY_ENV)) or _clean(os.environ.get(ALT_KEY_ENV))


def _fetch_direct(timeout: float = REQUEST_TIMEOUT_S) -> tuple[Optional[dict], Optional[str], Optional[float]]:
    """Fallback path: ``GET /v1/quota`` ourselves. Returns (body, error, retry_after)."""
    key = _api_key()
    if not key:
        return None, f"{KEY_ENV} is not set", None
    try:
        import httpx

        response = httpx.get(
            f"{_base_url()}/quota",
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout,
        )
    except Exception as exc:
        _note_call()
        return None, f"request failed: {type(exc).__name__}", None
    _note_call()
    if response.status_code == 429:
        try:
            retry_after = float(response.headers.get("retry-after") or 0) or None
        except (TypeError, ValueError):
            retry_after = None
        return None, "rate limited (429)", retry_after
    if response.status_code != 200:
        return None, f"HTTP {response.status_code}", None
    try:
        body = response.json()
    except Exception:
        return None, "response was not JSON", None
    return (body, None, None) if isinstance(body, dict) else (None, "response was not an object", None)


def _note_call() -> None:
    """Record that an upstream request just finished, for the 1 req/s spacing."""
    global _last_call_at
    _last_call_at = time.monotonic()


def _throttle() -> None:
    """Sleep until the previous upstream call is at least MIN_CALL_GAP_S old."""
    gap = MIN_CALL_GAP_S - (time.monotonic() - _last_call_at)
    if gap > 0:
        time.sleep(gap)


def _note_backoff(seconds: float) -> None:
    """Refuse to touch upstream again until ``seconds`` from now."""
    global _backoff_until
    with _backoff_lock:
        _backoff_until = max(_backoff_until, time.monotonic() + seconds)


def _backoff_remaining() -> float:
    with _backoff_lock:
        return max(0.0, _backoff_until - time.monotonic())


def _fetch_body() -> tuple[Optional[dict], Optional[str]]:
    """Prefer the provider profile hook, fall back to a direct request.

    At most ONE upstream request per cycle: the limiter is tight enough that a
    hook miss followed by a "just to be sure" direct call is what trips it.
    """
    cooling = _backoff_remaining()
    if cooling > 0:
        return None, f"rate limited — retrying in {int(cooling) + 1}s"

    if not _api_key():
        # No credentials: let the direct path produce the precise error.
        body, error, _retry_after = _fetch_direct()
        return (body, None) if body else (None, error)

    try:
        from providers import get_provider_profile

        profile = get_provider_profile("neuralwatt")
    except Exception:
        profile = None

    if profile is not None:
        try:
            snapshot = profile.fetch_account_usage(base_url=_base_url(), api_key=_api_key())
        except Exception as exc:
            _note_call()
            _note_backoff(BACKOFF_UNKNOWN_S)
            return None, f"provider hook raised {type(exc).__name__}"
        _note_call()
        raw = getattr(snapshot, "raw", None)
        if isinstance(raw, dict):
            return raw, None
        # The hook returns None for every failure (including 429) and keeps no
        # reason of its own, so charge a cool-off rather than probe again.
        _note_backoff(BACKOFF_UNKNOWN_S)
        return None, "provider hook returned no quota data"

    body, error, retry_after = _fetch_direct()
    if body:
        return body, None
    if error and "429" in error:
        _note_backoff(max(BACKOFF_429_S, retry_after or 0.0))
    else:
        _note_backoff(BACKOFF_UNKNOWN_S)
    return None, error


def _days_left(period_end: Optional[datetime]) -> Optional[float]:
    if period_end is None:
        return None
    return round((period_end - datetime.now(timezone.utc)).total_seconds() / 86400.0, 1)


def _parse_dt(value: Any) -> Optional[datetime]:
    text = _clean(value)
    if not text:
        return None
    text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _promo_configured() -> bool:
    """False when the promo is switched off by env — the row then disappears."""
    return _clean(os.environ.get(PROMO_ENV)).lower() not in ("off", "0", "false", "no")


def _normalize_model_id(value: Any) -> str:
    """``deepseek-ai/DeepSeek-V4.1-Flash`` → ``deepseek-v4.1-flash``."""
    text = _clean(value).lower()
    return text.rsplit("/", 1)[-1].replace("_", "-") if text else ""


def _promo_covers(requested: Any, served: Any) -> bool:
    """Does this request draw on the free allowance?

    Matched on EITHER model identity, because the promo names models while a
    request may arrive through a tracking alias (``nw-flash``). The documented
    exception is the speed lanes: ``-speed`` names are billed normally even when
    the backend model is covered.
    """
    req = _normalize_model_id(requested)
    if req.endswith("-speed"):
        return False
    covered = PROMO["covered_models"]
    return req in covered or _normalize_model_id(served) in covered


def _utc_day(now: datetime) -> tuple[datetime, datetime]:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def _summarize_covered(rows: list, day: str) -> dict:
    """Sum the covered rows of a ``by-model`` response into a Wh figure."""
    total_wh, requests = 0.0, 0
    by_model: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        kwh = _num(row.get("energy_kwh"))
        if kwh is None or kwh < 0:
            continue
        requested = _clean(row.get("requested_model"))
        served = _clean(row.get("served_model_id")) or _clean(row.get("model"))
        if not _promo_covers(requested, served):
            continue
        label = requested or served
        entry = by_model.setdefault(label, {"model": label, "wh": 0.0, "requests": 0})
        entry["wh"] += kwh * 1000.0
        count = _num(row.get("requests"))
        if count is not None:
            requests += int(count)
            entry["requests"] += int(count)
        total_wh += kwh * 1000.0
    models = sorted(by_model.values(), key=lambda m: -m["wh"])
    return {
        "day": day,
        "wh": round(total_wh, 1),
        "requests": requests,
        "models": [m | {"wh": round(m["wh"], 1)} for m in models],
    }


def _fetch_by_model(day_start: datetime, day_end: datetime,
                    timeout: float = REQUEST_TIMEOUT_S) -> tuple[Optional[dict], Optional[str]]:
    """``GET /v1/usage/by-model`` for one UTC day → covered-model summary."""
    key = _api_key()
    if not key:
        return None, f"{KEY_ENV} is not set"
    cooling = _backoff_remaining()
    if cooling > 0:
        return None, f"rate limited — retrying in {int(cooling) + 1}s"
    _throttle()
    try:
        import httpx

        response = httpx.get(
            f"{_base_url()}/usage/by-model",
            headers={"Authorization": f"Bearer {key}"},
            params={"start_date": day_start.isoformat(), "end_date": day_end.isoformat()},
            timeout=timeout,
        )
    except Exception as exc:
        _note_call()
        return None, f"request failed: {type(exc).__name__}"
    _note_call()
    if response.status_code == 429:
        try:
            retry_after = float(response.headers.get("retry-after") or 0) or None
        except (TypeError, ValueError):
            retry_after = None
        _note_backoff(max(BACKOFF_429_S, retry_after or 0.0))
        return None, "rate limited (429)"
    if response.status_code != 200:
        return None, f"HTTP {response.status_code}"
    try:
        body = response.json()
    except Exception:
        return None, "response was not JSON"
    if not isinstance(body, dict):
        return None, "response was not an object"

    # These usage endpoints silently fall back to their DEFAULT window when a
    # date does not parse (documented, unlike /v1/quota). A summary of the wrong
    # day would be a confident wrong number, so the window is checked.
    period = body.get("period") if isinstance(body.get("period"), dict) else {}
    returned = _parse_dt(period.get("start"))
    if returned is not None and returned.date() != day_start.date():
        return None, "upstream returned a different window"

    rows = body.get("products") or body.get("models") or []
    if not isinstance(rows, list):
        return None, "no per-model rows in the response"
    return _summarize_covered(rows, day_start.date().isoformat()), None


def _free_usage(now: datetime) -> tuple[Optional[dict], Optional[str]]:
    """Today's covered-model consumption, cached for ``FREE_TTL_S``.

    A failed refresh keeps the last good number (the day rarely changes fast)
    but returns the error alongside it, so the block can say it is stale.
    """
    day = now.date().isoformat()
    with _free_lock:
        cached = _free_cache["usage"]
        fresh = (cached is not None and _free_cache["day"] == day
                 and (time.monotonic() - _free_cache["at"]) < FREE_TTL_S)
    if fresh:
        return cached, None
    day_start, day_end = _utc_day(now)
    usage, error = _fetch_by_model(day_start, day_end)
    if usage is not None:
        with _free_lock:
            _free_cache.update({"day": day, "at": time.monotonic(), "usage": usage})
        return usage, None
    if cached is not None:
        return cached, error
    return None, error


def _free_allowance(plan: Any, weekend: bool, bonus_wh: float) -> tuple[float, float, float]:
    """(allowance Wh, base Wh, weekend multiplier) for this account and day."""
    base = PROMO["allowance_wh"].get(_clean(plan).lower(), PROMO["default_allowance_wh"])
    multiplier = PROMO["weekend_multiplier"] if weekend else 1.0
    return round(base * multiplier + bonus_wh, 1), base, multiplier


def _free_energy(plan: Any, bonus_wh: float, now: datetime) -> dict:
    """The ``free_energy`` block the chip renders.

    ``used_wh`` is an ESTIMATE: the allowance itself is configuration (the API
    never reports the remaining free balance), while the consumption behind it is
    measured from ``/v1/usage/by-model``.
    """
    start, end = _parse_dt(PROMO["start"]), _parse_dt(PROMO["end"])
    active = bool(_promo_configured() and start and end and start <= now < end)
    weekend = now.weekday() >= 5
    allowance, base, multiplier = _free_allowance(plan, weekend, bonus_wh)
    day_start, day_end = _utc_day(now)

    block: dict[str, Any] = {
        "active": active,
        "derived": True,
        "promo_start": PROMO["start"],
        "promo_end": PROMO["end"],
        "docs": PROMO["docs"],
        "covered_models": list(PROMO["covered_models"]),
        "day_start": day_start.isoformat(),
        "day_end": day_end.isoformat(),
        "weekend": weekend,
        "weekend_multiplier": multiplier,
        "base_wh": base,
        "bonus_wh": bonus_wh,
        "allowance_wh": allowance,
        "used_wh": None,
        "consumed_wh": None,
        "remaining_wh": None,
        "pct_used": None,
        "exhausted": False,
        "requests": 0,
        "models": [],
        "error": None,
    }
    if not active:
        return block

    usage, error = _free_usage(now)
    if usage is None:
        return block | {"error": error or "no usage data"}
    consumed = usage["wh"]
    used = min(consumed, allowance) if allowance is not None else consumed
    return block | {
        "consumed_wh": round(consumed, 1),
        "used_wh": round(used, 1),
        "remaining_wh": None if allowance is None else round(max(0.0, allowance - used), 1),
        "pct_used": None if not allowance else round(min(100.0, consumed / allowance * 100.0), 1),
        # The allowance is drawn first, so covered consumption past it is exactly
        # the point where billing resumed.
        "exhausted": bool(allowance and consumed >= allowance - 0.05),
        "requests": usage["requests"],
        "models": usage["models"],
        "error": error,
    }


def _normalize(body: dict) -> dict:
    """``/v1/quota`` body → the flat payload the status-bar chip renders.

    Percentages are on the **charged** basis (``subscription.kwh_used`` /
    ``kwh_included``): that is what draws the allowance. ``usage.*.energy_kwh``
    is consumed energy, never discounted by the flex multiplier, so it cannot
    answer "how much of my plan is left".
    """
    balance = body.get("balance") if isinstance(body.get("balance"), dict) else {}
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    limits = body.get("limits") if isinstance(body.get("limits"), dict) else {}
    subscription = body.get("subscription") if isinstance(body.get("subscription"), dict) else None

    payload: dict[str, Any] = {
        "available": subscription is not None,
        "snapshot_at": body.get("snapshot_at"),
        "accounting_method": balance.get("accounting_method"),
        "credits_remaining_usd": _num(balance.get("credits_remaining_usd")),
        "credits_total_usd": _num(balance.get("total_credits_usd")),
        "rate_limit_tier": limits.get("rate_limit_tier"),
    }

    month = usage.get("current_month") if isinstance(usage.get("current_month"), dict) else {}
    lifetime = usage.get("lifetime") if isinstance(usage.get("lifetime"), dict) else {}
    payload |= {
        "month_requests": _num(month.get("requests")),
        "month_tokens": _num(month.get("tokens")),
        "month_energy_kwh": _num(month.get("energy_kwh")),
        "lifetime_requests": _num(lifetime.get("requests")),
        "lifetime_tokens": _num(lifetime.get("tokens")),
        "lifetime_energy_kwh": _num(lifetime.get("energy_kwh")),
        "lifetime_cost_usd": _num(lifetime.get("cost_usd")),
    }

    if subscription is None:
        payload["error"] = "no active subscription on this account"
        return payload

    included = _num(subscription.get("kwh_included"))
    used = _num(subscription.get("kwh_used"))
    remaining = _num(subscription.get("kwh_remaining"))
    if remaining is None and included is not None and used is not None:
        remaining = max(0.0, included - used)

    period_end = _parse_dt(subscription.get("current_period_end"))
    pct_remaining = None
    if included and remaining is not None:
        pct_remaining = max(0.0, min(100.0, remaining / included * 100.0))

    payload |= {
        "plan": subscription.get("plan"),
        "status": subscription.get("status"),
        "billing_interval": subscription.get("billing_interval"),
        "auto_renew": subscription.get("auto_renew"),
        "kwh_included": included,
        "kwh_used": used,
        "kwh_remaining": remaining,
        "pct_remaining": pct_remaining,
        "in_overage": bool(subscription.get("in_overage")),
        "period_start": subscription.get("current_period_start"),
        "period_end": subscription.get("current_period_end"),
        "days_left": _days_left(period_end),
    }
    return payload


def _cached_payload() -> dict:
    with _cache_lock:
        return _cache["payload"] or {}


def _store(payload: dict) -> None:
    with _cache_lock:
        _cache["at"] = time.monotonic()
        _cache["payload"] = payload


def _quota_payload(force: bool) -> dict:
    """Current Neuralwatt energy allowance.

    Serves the last good snapshot (``stale: true``) rather than an error when
    upstream is unreachable, so the chip keeps a real number on screen.
    """
    with _cache_lock:
        fresh = _cache["payload"] is not None and (time.monotonic() - _cache["at"]) < CACHE_TTL_S
    if fresh and not force:
        return _cached_payload() | {"stale": False, "cached": True}

    body, error = _fetch_body()
    if body:
        payload = _normalize(body) | {
            "stale": False,
            "cached": False,
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if payload.get("available"):
            _store(payload)
        return payload

    previous = _cached_payload()
    if previous:
        return previous | {"stale": True, "cached": True, "error": error}
    return {
        "available": False,
        "stale": False,
        "cached": False,
        "error": error or "no quota data",
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


@router.get("/quota")
def get_quota(force: bool = False, bonus_wh: Optional[float] = None) -> dict:
    """Quota snapshot plus the derived daily free-energy block.

    ``bonus_wh`` overrides the documented +50 Wh email-subscriber bonus (0 turns
    it off); omitted means the promo's default. It is the one input the API
    cannot answer, so the chip lets the user correct it.
    """
    payload = _quota_payload(force)
    bonus = PROMO["email_bonus_wh"] if bonus_wh is None else max(0.0, min(500.0, bonus_wh))
    payload["free_energy"] = _free_energy(payload.get("plan"), bonus, datetime.now(timezone.utc))
    return payload
