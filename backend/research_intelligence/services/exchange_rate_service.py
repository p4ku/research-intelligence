"""
Exchange Rate Service for Currency Conversions (ECB / European Central Bank).
Fetches and caches daily USD to EUR exchange rates with Redis caching,
PostgreSQL persistence, and graceful fallback mechanisms.
"""

import json
import logging
import os
import ssl
import urllib.request
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

logger = logging.getLogger(__name__)

# Fallback exchange rate if both network, Redis, and database are unavailable
DEFAULT_USD_TO_EUR_RATE = Decimal(os.environ.get("DEFAULT_USD_TO_EUR_RATE", "0.945000"))
REDIS_RATE_KEY_PREFIX = "sri:rates:USD_EUR"


def _get_redis_client():
    """Returns a connected Redis client or None if Redis is unreachable."""
    try:
        import redis
        from django.conf import settings

        broker_url = (
            getattr(settings, "CELERY_BROKER_URL", None)
            or os.environ.get("REDIS_URL")
            or "redis://localhost:6379/0"
        )
        clean_url = str(broker_url).replace("ssl_cert_reqs=CERT_NONE", "ssl_cert_reqs=none")
        if "rediss://" in clean_url:
            return redis.from_url(
                clean_url,
                ssl_cert_reqs=ssl.CERT_NONE,
                socket_connect_timeout=1.0,
                socket_timeout=1.0,
                decode_responses=True,
            )
        return redis.from_url(
            clean_url,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
            decode_responses=True,
        )
    except Exception as e:
        logger.debug(f"Redis unavailable for exchange rates: {e}")
        return None


def fetch_ecb_rate_from_api() -> Optional[Decimal]:
    """
    Fetches the latest official European Central Bank (ECB) USD -> EUR exchange rate
    via the public Frankfurter API.
    """
    url = "https://api.frankfurter.dev/v1/latest?base=USD&symbols=EUR"
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "ResearchIntelligence/1.0 (ECB Rate Service)"}
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                rate_val = data.get("rates", {}).get("EUR")
                if rate_val:
                    return Decimal(str(rate_val)).quantize(Decimal("0.000001"))
    except Exception as err:
        logger.warning(f"Could not fetch ECB rate from Frankfurter API: {err}")
    return None


def get_usd_to_eur_rate(target_date: Optional[date] = None) -> Decimal:
    """
    Retrieves the daily USD to EUR exchange rate.
    Resolution order:
    1. Environment variable override 'USD_TO_EUR_RATE' (if explicitly configured)
    2. Redis cache for the target date (TTL 24 hours)
    3. Database table 'DailyExchangeRate' for target date
    4. Live ECB API fetch (Frankfurter) -> stores into DB & Redis
    5. Most recent recorded exchange rate in DB
    6. System fallback constant (0.945000)
    """
    # 1. Environment variable override
    env_override = os.environ.get("USD_TO_EUR_RATE")
    if env_override:
        try:
            return Decimal(env_override).quantize(Decimal("0.000001"))
        except Exception:
            pass

    target_d = target_date or datetime.now(timezone.utc).date()
    date_str = target_d.isoformat()
    cache_key = f"{REDIS_RATE_KEY_PREFIX}:{date_str}"

    # 2. Redis Cache Lookup
    r = _get_redis_client()
    if r:
        try:
            cached_val = r.get(cache_key)
            if cached_val:
                return Decimal(cached_val).quantize(Decimal("0.000001"))
        except Exception as err:
            logger.debug(f"Redis cache read error for rate: {err}")

    # 3. Database Lookup
    try:
        from research_intelligence.models.audit import DailyExchangeRate
        db_rate = DailyExchangeRate.objects.filter(
            date=target_d,
            from_currency="USD",
            to_currency="EUR"
        ).first()
        if db_rate:
            rate_dec = db_rate.rate
            if r:
                try:
                    r.set(cache_key, str(rate_dec), ex=86400)
                except Exception:
                    pass
            return rate_dec
    except Exception as db_err:
        logger.debug(f"DB lookup error for exchange rate: {db_err}")

    # 4. Fetch from ECB API
    live_rate = fetch_ecb_rate_from_api()
    if live_rate:
        try:
            from research_intelligence.models.audit import DailyExchangeRate
            DailyExchangeRate.objects.update_or_create(
                date=target_d,
                from_currency="USD",
                to_currency="EUR",
                defaults={"rate": live_rate, "source": "ECB"}
            )
        except Exception as store_err:
            logger.debug(f"Could not store daily exchange rate in DB: {store_err}")

        if r:
            try:
                r.set(cache_key, str(live_rate), ex=86400)
            except Exception:
                pass
        return live_rate

    # 5. Fallback to latest known DB rate
    try:
        from research_intelligence.models.audit import DailyExchangeRate
        latest_db_rate = DailyExchangeRate.objects.filter(
            from_currency="USD",
            to_currency="EUR"
        ).order_by("-date").first()
        if latest_db_rate:
            return latest_db_rate.rate
    except Exception:
        pass

    # 6. Global default fallback
    return DEFAULT_USD_TO_EUR_RATE
