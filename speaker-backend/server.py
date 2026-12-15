"""
===============================================================================
server.py — YHealth Smart Speaker Cloud Relay & Clinical AI Gateway (FastAPI)
===============================================================================
Thin entrypoint wiring the modular ``app.*`` packages:
  - ``app.config``:      Environment, constants, logging, IST helpers
  - ``app.audio_codec``: PCM normalization, 24k->16k resampler, IMA-ADPCM, TTS
  - ``app.redis_store``: Shared HTTP/Redis clients & TTL conversation state
  - ``app.patient_api``: API 1 roster, API 2 persona, doctor persona, matching
  - ``app.prompts``:     System prompts & Gemini Live tool declarations
  - ``app.telemetry``:   Device lookup, fleet status/conversation relay, health
  - ``app.tools``:       Tool execution handlers (notes, alerts, consultations)
  - ``app.routes``:      REST endpoints & legacy ``/api/chat-audio``
  - ``app.ws_gateway``:  YSpeak v1 WebSocket gateway & Gemini Live relay
===============================================================================
"""

import asyncio
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

# Re-export core symbols for backwards compatibility
from app.audio_codec import (  # noqa: F401
    SmoothResampler24kTo16k,
    boost_chunk_gain,
    compute_pcm16_rms,
    decode_ima_adpcm_frame,
    encode_ima_adpcm_frame,
    pcm_to_wav,
    process_audio_pcm,
    text_to_pcm_16k,
)
from app.config import (  # noqa: F401
    API1_REQUEST_TIMEOUT_S,
    FALLBACK_LIVE_MODELS,
    FALLBACK_MODELS,
    PATIENTS_API_DOCTOR_ID,
    get_current_ist_datetime,
    get_current_ist_time_str,
    get_today_date_str,
    logger,
)
from app.patient_api import (  # noqa: F401
    async_fetch_doctor_persona,
    async_fetch_patient_list,
    async_fetch_patient_persona,
    build_tool_patient_data,
    clean_persona_dict,
    match_patients,
    resolve_patient,
    resolve_patient_by_phone_last4,
    slice_patient_persona,
    summarize_persona_for_tool_response,
)
from app.prompts import build_doctor_agent_prompt, build_live_tools, part_of_day  # noqa: F401
from app.redis_store import (  # noqa: F401
    _runtime_metrics,
    _url_for_log,
    _warn_redis_once,
    close_clients,
    delete_conversation_state,
    get_conversation_state,
    get_http_client,
    get_redis_client,
    redis_delete,
    redis_get_json,
    redis_get_json_with_ttl,
    redis_set_json,
    set_conversation_state,
)
from app.routes import STATIC_DIR, call_gemini_api, router as api_router  # noqa: F401
from app.telemetry import (  # noqa: F401
    ACTIVE_ESP_CONNECTIONS,
    _active_device_sockets,
    _device_assignments,
    _device_health,
    format_network_strength,
    log_network_event,
    lookup_hardware_device,
)
from app.tools import _clinical_notes, _escalated_alerts, run_tool  # noqa: F401
from app.ws_gateway import _is_gemini_spending_cap_error, websocket_live_stream, ws_router  # noqa: F401


@asynccontextmanager
async def lifespan(app: FastAPI):
    gemini_key = os.getenv("GEMINI_API_KEY")
    if not gemini_key or gemini_key == "YOUR_GEMINI_API_KEY_HERE":
        logger.warning("⚠️  GEMINI_API_KEY is not set in backend/.env!")
    else:
        logger.info(f"✅ GEMINI_API_KEY present. Live model: '{FALLBACK_LIVE_MODELS[0]}'")
    redis = get_redis_client()
    if redis is not None:
        try:
            await redis.ping()
            logger.info("✅ Redis cache connected")
        except Exception as exc:
            _warn_redis_once(f"Configured Redis endpoint is not reachable; using in-memory fallback ({type(exc).__name__}).")

    async def prewarm_roster():
        if PATIENTS_API_DOCTOR_ID:
            try:
                roster = await asyncio.wait_for(
                    async_fetch_patient_list(PATIENTS_API_DOCTOR_ID, force_refresh=True),
                    timeout=API1_REQUEST_TIMEOUT_S + 1.5,
                )
                if roster:
                    logger.info(f"⚡ Roster cache pre-warmed: {len(roster)} patients in RAM")
            except Exception as e:
                logger.warning("Roster pre-warm skipped (%s)", type(e).__name__)
        else:
            logger.info("⚡ Dynamic multi-tenant voice gateway active (lazy-loading rosters on device connection)")

    # Start serving WebSockets immediately; a slow API 1 must not delay app startup.
    prewarm_task = asyncio.create_task(prewarm_roster(), name="api1-roster-prewarm")
    yield
    if not prewarm_task.done():
        prewarm_task.cancel()
        await asyncio.gather(prewarm_task, return_exceptions=True)
    await close_clients()


app = FastAPI(title="ESP32-S3 Gemini Voice Assistant", lifespan=lifespan)


@app.middleware("http")
async def log_inbound_http_request(request: Request, call_next):
    started = time.perf_counter()
    url = _url_for_log(request.url)
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("HTTP IN !! %s %s duration_ms=%.1f", request.method, url, (time.perf_counter() - started) * 1000)
        raise
    # Avoid drowning Grafana Loki with / healthcheck pings every 30s
    if request.url.path not in ("/", "/health", "/favicon.ico"):
        logger.info(
            "HTTP IN <- %s %s status=%s duration_ms=%.1f",
            request.method,
            url,
            response.status_code,
            (time.perf_counter() - started) * 1000,
        )
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

app.router.routes.extend(api_router.routes)
app.router.routes.extend(ws_router.routes)


if __name__ == "__main__":
    import subprocess
    import uvicorn

    port = int(os.getenv("PORT", 8008))

    # Auto-free port if another stale instance is still holding it (Eliminates Errno 10048)
    try:
        current_pid = os.getpid()
        cmd = f'netstat -aon | findstr ":{port}" | findstr "LISTENING"'
        res = subprocess.run(cmd, shell=True, capture_output=True, text=True)
        for line in res.stdout.strip().splitlines():
            tokens = line.strip().split()
            if tokens:
                owner_pid = int(tokens[-1])
                if owner_pid != current_pid and owner_pid > 0:
                    logger.info(f"⚡ Port {port} held by stale process {owner_pid}. Auto-terminating...")
                    subprocess.run(f"taskkill /F /PID {owner_pid}", shell=True, capture_output=True)
                    time.sleep(0.6)
    except Exception as e:
        logger.debug(f"Port clear check: {e}")

    logger.info(f"Starting server on port {port}...")
    uvicorn.run(app, host="0.0.0.0", port=port, ws_ping_interval=20.0, ws_ping_timeout=20.0, timeout_keep_alive=600)
