"""
Layer: Foundation (Leaf — zero ``app.*`` dependencies).
Owns: Environment loading, logging setup, model/API/Redis/audio constants,
      YSpeak v1 close codes, and IST date/time helpers.
Called by: All ``app.*`` modules and ``server.py``.
"""

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("gemini-backend")

_URL_RE = re.compile(r"https?://\S+|www\.\S+|s3://\S+")

# ==========================================================
# MODEL & API CONFIG
# ==========================================================
# Models for the (non-live) REST endpoint /api/chat-audio
FALLBACK_MODELS = [
    os.getenv("GEMINI_MODEL", "gemini-3.8-flash-tts"),
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.5-transcribe",
    "gemini-2.5-flash",
]

# Models for the Live WebSocket relay
FALLBACK_LIVE_MODELS = [
    os.getenv("GEMINI_LIVE_MODEL", "gemini-3.1-flash-live-preview"),
    "gemini-3.1-flash-live-preview",
]
LIVE_API_VERSION = os.getenv("GEMINI_API_VERSION", "v1alpha")

# Environment Switch: 'staging' or 'production' (controlled via APP_ENV in .env)
APP_ENV = os.getenv("APP_ENV", "staging").strip().lower()
_ENV_PREFIX = "PROD_" if APP_ENV in ("prod", "production") else "STAGING_"


def _env_url(key: str, staging_default: str, prod_default: str) -> str:
    explicit = (os.getenv(key) or "").strip()
    if explicit:
        return explicit
    prefixed = (os.getenv(f"{_ENV_PREFIX}{key}") or "").strip()
    if prefixed:
        return prefixed
    return prod_default if _ENV_PREFIX == "PROD_" else staging_default


# Keep the API 1 roster ID configurable independently from the websocket route.
PATIENTS_API_BASE_URL = _env_url(
    "PATIENTS_API_BASE_URL",
    "http://200.97.162.162:8000/agent/patients",
    "https://ychat-be.yhealth.me/agent/patients",
)
DEFAULT_DOCTOR_ID = os.getenv("DEFAULT_DOCTOR_ID", None)
PATIENTS_API_DOCTOR_ID = os.getenv("PATIENTS_API_DOCTOR_ID", None)
DEFAULT_DOCTOR_NAME = os.getenv("DEFAULT_DOCTOR_NAME", "Doctor")
DEFAULT_DOCTOR_SPECIALIZATION = os.getenv("DEFAULT_DOCTOR_SPECIALIZATION", "Specialist")
DEFAULT_DOCTOR_CLINIC = os.getenv("DEFAULT_DOCTOR_CLINIC", "Clinic")
PERSONA_API_BASE_URL = _env_url(
    "PERSONA_API_BASE_URL",
    "http://200.97.162.162:8000/persona-hardware",
    "https://ychat-be.yhealth.me/persona-hardware",
)
DOCTOR_PERSONA_API_BASE_URL = _env_url(
    "DOCTOR_PERSONA_API_BASE_URL",
    "http://200.97.162.162:8000/agent/doctor-chat",
    "https://ychat-be.yhealth.me/agent/doctor-chat",
)
REDIS_DOCTOR_PERSONA_TTL_S = int(os.getenv("REDIS_DOCTOR_PERSONA_TTL_S", "86400"))
PERSONA_HARDWARE_TOKEN = os.getenv("PERSONA_HARDWARE_TOKEN", "7c875373n3c8502c75921593nc49nccn753")
DEVICE_LOOKUP_API_URL = _env_url(
    "DEVICE_LOOKUP_API_URL",
    "https://bs.y-health.in:9090/api/hardware/device-lookup",
    "https://b1.y-health.in/api/hardware/device-lookup",
)
DEVICE_LOOKUP_API_KEY = os.getenv(
    "DEVICE_LOOKUP_API_KEY",
    "KHzGy8Q68DI2r663OsLmWTPYYJtRL3fquxIuEDi6lSnxpyW9Too5TImJ2npwzJFgEc2306UDECCB61IyPqgcBvZErNScKaJsDV125K6M9RbYwrsvUjB0Bl1AJtPE1zzR",
)
SPEAKER_TOKEN = os.getenv("SPEAKER_TOKEN", "")

# ==========================================================
# AUDIO / PACING CONSTANTS
# ==========================================================
# Audio / pacing (ESP32 plays 16kHz mono s16 => 32000 bytes/s)
BYTES_PER_SEC_OUT = 32000.0
OUT_GAIN = float(os.getenv("GEMINI_OUT_GAIN", "0.46"))       # applied while resampling 24k->16k
IN_GAIN = float(os.getenv("GEMINI_IN_GAIN", "1.4"))          # mic boost
MAX_LEAD_S = float(os.getenv("PLAYBACK_MAX_LEAD_S", "0.4"))  # tight low-latency headroom in ESP playback ring
TARGET_LEAD_S = float(os.getenv("PLAYBACK_TARGET_LEAD_S", "0.2"))
# Small PCM WebSocket frames avoid a burst filling the ESP32 playback ring.
# Keep this well below the device's 32 KiB transport buffer.
AUDIO_WS_CHUNK_BYTES = max(512, min(4096, int(os.getenv("AUDIO_WS_CHUNK_BYTES", "2048"))))
if AUDIO_WS_CHUNK_BYTES & 1:
    AUDIO_WS_CHUNK_BYTES -= 1
POST_PLAYBACK_MUTE_S = 0.6                                   # ignore mic this long after the speaker finishes

# ==========================================================
# CACHE, TIMEOUT & REDIS CONSTANTS
# ==========================================================
CACHE_TTL_ROSTER_S = 600
CACHE_TTL_PERSONA_S = 300
MAX_TOOL_RECORD_CHARS = int(os.getenv("MAX_TOOL_RECORD_CHARS", "4500"))
API1_REQUEST_TIMEOUT_S = float(os.getenv("API1_REQUEST_TIMEOUT_S", "35.0"))
API2_REQUEST_TIMEOUT_S = float(os.getenv("API2_REQUEST_TIMEOUT_S", "8.0"))
API2_MAX_ATTEMPTS = max(1, min(3, int(os.getenv("API2_MAX_ATTEMPTS", "2"))))
TOOL_TIMEOUT_S = float(os.getenv("PATIENT_LOOKUP_TIMEOUT_S", "45.0"))
GEMINI_NO_PROGRESS_TIMEOUT_S = float(os.getenv("GEMINI_NO_PROGRESS_TIMEOUT_S", "8.0"))
UNCLEAR_SPEECH_TIMEOUT_S = float(os.getenv("UNCLEAR_SPEECH_TIMEOUT_S", "3.5"))
MAX_UNCLEAR_STREAK = int(os.getenv("MAX_UNCLEAR_STREAK", "3"))
REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
REDIS_TLS = os.getenv("REDIS_TLS", "0").strip().lower() in {"1", "true", "yes", "on"}
REDIS_KEY_PREFIX = os.getenv("REDIS_KEY_PREFIX", "yhealth-assistant")
REDIS_ROSTER_TTL_S = int(os.getenv("REDIS_ROSTER_TTL_S", "86400"))
REDIS_SESSION_TTL_S = int(os.getenv("REDIS_SESSION_TTL_S", "1800"))
REDIS_PENDING_TTL_S = int(os.getenv("REDIS_PENDING_TTL_S", "180"))
REDIS_PERSONA_MAP_TTL_S = int(os.getenv("REDIS_PERSONA_MAP_TTL_S", str(REDIS_ROSTER_TTL_S)))
PERSONA_ID_FALLBACK_TO_ROSTER_ID = os.getenv("PERSONA_ID_FALLBACK_TO_ROSTER_ID", "1").strip().lower() in {"1", "true", "yes", "on"}

# =============================================================================
# YSPEAK PROTOCOL V1 CLOSE CODES (Appendix B & Section 7)
# =============================================================================
YSPEAK_CLOSE_NORMAL = 1000
YSPEAK_CLOSE_DEPLOY = 1001
YSPEAK_CLOSE_AUTH_FAILED = 4001
YSPEAK_CLOSE_UNASSIGNED = 4002
YSPEAK_CLOSE_UNAUTHORIZED = YSPEAK_CLOSE_UNASSIGNED
YSPEAK_CLOSE_SUSPENDED = 4003
YSPEAK_CLOSE_HELLO_TIMEOUT = 4004
YSPEAK_CLOSE_PERSONA_UNAVAILABLE = 4005
YSPEAK_CLOSE_REPLACED = 4009
YSPEAK_CLOSE_IDLE_TIMEOUT = 4010
YSPEAK_CLOSE_MAX_SESSION = 4011
YSPEAK_CLOSE_GEMINI_ERROR = 4012


# ==========================================================
# IST TIME / DATE HELPERS
# ==========================================================
def get_current_ist_datetime() -> datetime:
    """Return the current datetime in Indian Standard Time (Asia/Kolkata, UTC+5:30)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(os.getenv("TZ_NAME", "Asia/Kolkata")))
    except Exception:
        return datetime.now(timezone(timedelta(hours=5, minutes=30), name="IST"))


def get_current_ist_time_str() -> str:
    """Return formatted time in IST (e.g., '1:05 PM IST')."""
    dt = get_current_ist_datetime()
    return dt.strftime("%I:%M %p IST").lstrip("0")


def get_today_date_str() -> str:
    """Return today's date formatted as YYYY-MM-DD in IST timezone (fallback to system date)."""
    return get_current_ist_datetime().strftime("%Y-%m-%d")
