"""
Layer: Infrastructure & State Store (depends ONLY on ``app.config``).
Owns: Shared ``httpx.AsyncClient``, ``Redis`` client with in-memory fallback,
      outbound HTTP logging hooks, runtime metrics, and active-patient/session TTL state.
Called by: ``app.patient_api``, ``app.routes``, ``app.ws_gateway``, and ``server.py``.
"""

import json
import re
import time

import httpx

try:
    from redis.asyncio import Redis as AsyncRedis
except ImportError:  # Allows the backend to start before the Redis extra is installed.
    AsyncRedis = None

from app.config import (
    REDIS_KEY_PREFIX,
    REDIS_ROSTER_TTL_S,
    REDIS_TLS,
    REDIS_URL,
    logger,
)

# ==========================================================
# SHARED CLIENT / FALLBACK / METRICS STATE
# ==========================================================
_http_client = None
_redis_client = None
_redis_warning_at = 0.0
_session_state_fallback = {}

_runtime_metrics = {
    "started_at": time.time(),
    "ws_connected": 0,
    "ws_disconnected": 0,
    "ws_active": 0,
    "gemini_sessions": 0,
    "gemini_reconnects": 0,
    "api1_requests": 0,
    "api1_failures": 0,
    "api1_last_latency_ms": None,
    "api2_requests": 0,
    "api2_retries": 0,
    "api2_failures": 0,
    "api2_last_latency_ms": None,
}


def _metric_inc(name: str, amount: int = 1):
    _runtime_metrics[name] = int(_runtime_metrics.get(name, 0)) + amount


def _url_for_log(url):
    """Return a URL safe for access logs (omit query values and credentials)."""
    try:
        parsed = httpx.URL(str(url))
        return str(parsed.copy_with(query=None, username="", password=""))
    except Exception:
        return "<unavailable-url>"


async def _log_outbound_request(request):
    request.extensions["backend_log_started_at"] = time.perf_counter()
    logger.info("HTTP OUT -> %s %s", request.method, _url_for_log(request.url))


async def _log_outbound_response(response):
    started = response.request.extensions.get("backend_log_started_at")
    elapsed_ms = (time.perf_counter() - started) * 1000 if started else -1
    logger.info(
        "HTTP OUT <- %s %s status=%s duration_ms=%.1f",
        response.request.method,
        _url_for_log(response.request.url),
        response.status_code,
        elapsed_ms,
    )


def get_http_client():
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(5.0, connect=2.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            event_hooks={"request": [_log_outbound_request], "response": [_log_outbound_response]},
        )
    return _http_client


def get_redis_client():
    global _redis_client
    if AsyncRedis is None:
        return None
    if _redis_client is None:
        redis_url = REDIS_URL
        if REDIS_TLS and redis_url.startswith("redis://"):
            redis_url = "rediss://" + redis_url[len("redis://"):]
        _redis_client = AsyncRedis.from_url(
            redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=2.0,
            socket_timeout=3.0,
            health_check_interval=30,
        )
    return _redis_client


async def close_clients():
    """Close shared HTTP and Redis clients during FastAPI lifespan shutdown."""
    global _http_client, _redis_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
    if _redis_client is not None:
        try:
            await _redis_client.aclose()
        except Exception:
            pass


def _redis_key(*parts: str) -> str:
    safe_parts = [re.sub(r"[^A-Za-z0-9_-]", "_", str(part)) for part in parts]
    return ":".join([REDIS_KEY_PREFIX, *safe_parts])


def _warn_redis_once(message: str):
    global _redis_warning_at
    now = time.monotonic()
    if now - _redis_warning_at >= 60:
        logger.warning(message)
        _redis_warning_at = now


async def redis_get_json(key: str):
    client = get_redis_client()
    if client is None:
        _warn_redis_once("Redis package is not installed; using the in-memory cache fallback.")
        return None
    try:
        raw = await client.get(key)
        return json.loads(raw) if raw else None
    except Exception as exc:
        _warn_redis_once(f"Redis is unavailable; using the in-memory cache fallback ({type(exc).__name__}).")
        return None


async def redis_get_json_with_ttl(key: str):
    """Read a Redis value and its remaining TTL together for bounded stale fallback."""
    client = get_redis_client()
    if client is None:
        return None, 0
    try:
        pipe = client.pipeline(transaction=False)
        pipe.get(key)
        pipe.ttl(key)
        raw, ttl = await pipe.execute()
        value = json.loads(raw) if raw else None
        # Keys without TTL are bounded locally to the configured cache lifetime.
        ttl = REDIS_ROSTER_TTL_S if int(ttl) == -1 else max(0, int(ttl))
        return value, ttl
    except Exception as exc:
        _warn_redis_once(f"Redis roster TTL read failed ({type(exc).__name__}); using the normal cache path.")
        # Without a reliable expiry, don't extend the lifetime of a stale roster.
        return await redis_get_json(key), 0


async def redis_set_json(key: str, value, ttl_seconds: int):
    client = get_redis_client()
    if client is None:
        return False
    try:
        await client.set(key, json.dumps(value, ensure_ascii=False, separators=(",", ":")), ex=max(1, ttl_seconds))
        return True
    except Exception as exc:
        _warn_redis_once(f"Redis write failed; using the in-memory cache fallback ({type(exc).__name__}).")
        return False


async def redis_delete(key: str):
    client = get_redis_client()
    if client is None:
        return
    try:
        await client.delete(key)
    except Exception as exc:
        _warn_redis_once(f"Redis delete failed ({type(exc).__name__}).")


def _session_key(doctor_id: str, connection_id: str, kind: str) -> str:
    return _redis_key("session", doctor_id, connection_id, kind)


async def get_conversation_state(doctor_id: str, connection_id: str, kind: str):
    key = _session_key(doctor_id, connection_id, kind)
    value = await redis_get_json(key)
    if value is not None:
        return value
    cached = _session_state_fallback.get(key)
    if cached:
        expires_at, fallback_value = cached
        if expires_at > time.monotonic():
            return fallback_value
        _session_state_fallback.pop(key, None)
    return None


async def set_conversation_state(doctor_id: str, connection_id: str, kind: str, value, ttl_seconds: int):
    key = _session_key(doctor_id, connection_id, kind)
    _session_state_fallback[key] = (time.monotonic() + ttl_seconds, value)
    await redis_set_json(key, value, ttl_seconds)


async def delete_conversation_state(doctor_id: str, connection_id: str, kind: str):
    key = _session_key(doctor_id, connection_id, kind)
    _session_state_fallback.pop(key, None)
    await redis_delete(key)
