# YHealth Speaker Backend Architecture

The `speaker-backend` FastAPI gateway is organized as a **strictly unidirectional, acyclic dependency DAG** under `speaker-backend/app/`, with `server.py` acting as a thin entrypoint (~190 lines) that wires lifespan, middleware, static assets, REST routes, and WebSocket routes.

## Module Dependency DAG

```mermaid
flowchart TD
    server["server.py (FastAPI Entrypoint & Re-exports)"]
    routes["app/routes.py (15 REST Endpoints)"]
    ws["app/ws_gateway.py (YSpeak v1 WebSocket & Gemini Live Relay)"]
    tools["app/tools.py (Tool Dispatcher)"]
    patient["app/patient_api.py (API 1/2, Fuzzy Match, Persona Slicing)"]
    prompts["app/prompts.py (System Prompts & Tool Schemas)"]
    telemetry["app/telemetry.py (Device Lookup, Fleet Relay, Registries)"]
    redis["app/redis_store.py (HTTP/Redis Clients & TTL Session State)"]
    audio["app/audio_codec.py (PCM, 24k->16k Resampler, ADPCM, TTS)"]
    config["app/config.py (Env, Constants, IST Helpers, Logger)"]

    server --> routes
    server --> ws
    routes --> tools
    routes --> patient
    routes --> prompts
    routes --> telemetry
    routes --> redis
    routes --> audio
    routes --> config
    ws --> tools
    ws --> patient
    ws --> prompts
    ws --> telemetry
    ws --> redis
    ws --> audio
    ws --> config
    tools --> patient
    tools --> prompts
    tools --> config
    patient --> redis
    patient --> config
    prompts --> config
    telemetry --> config
    redis --> config
    audio --> config
```

## Module Inventory

| Module | Layer | Owns | Direct `app.*` Dependencies |
| :--- | :--- | :--- | :--- |
| `app/config.py` | Foundation (Leaf) | `.env` loading, `logger`, model/API/Redis/audio constants, `YSPEAK_CLOSE_*`, IST helpers | None |
| `app/audio_codec.py` | Media & Codec | PCM normalization/RMS/gain, `SmoothResampler24kTo16k`, IMA-ADPCM framing (`<hBB`), `edge-tts` | `app.config` |
| `app/redis_store.py` | Infrastructure | Shared `httpx.AsyncClient` & `AsyncRedis` clients, HTTP logging hooks, `_runtime_metrics`, session TTL state | `app.config` |
| `app/prompts.py` | AI Prompts | `part_of_day`, `build_doctor_agent_prompt`, `build_live_tools` | `app.config` |
| `app/telemetry.py` | Fleet & Telemetry | `lookup_hardware_device`, fleet DB sync/relay, network banners, `ACTIVE_ESP_CONNECTIONS`, `_device_health` | `app.config` |
| `app/patient_api.py` | Clinical Domain | API 1 roster, API 2 persona-hardware (+ identity check), doctor persona, fuzzy `match_patients`, persona slicing | `app.config`, `app.redis_store` |
| `app/tools.py` | AI Tool Execution | `run_tool` dispatcher (`load_patient_record`, `add_clinical_note`, `escalate_alert`, `get_doctor_consultations`, `get_current_time`) | `app.config`, `app.patient_api`, `app.prompts` |
| `app/routes.py` | HTTP Transport | 15 REST endpoints (`/v1/heartbeat`, `/v1/config`, `/api/fleet/assign`, `/api/clinical-notes`, `/api/patients`, `/api/token-metrics`, `/api/speakers/*`, `/api/chat-audio`, `/`, `/app`) | Lower `app.*` modules |
| `app/ws_gateway.py` | WebSocket Gateway | YSpeak v1 (`/v1/live`, `/ws/live`, `/ws/live/{session_id}`, `/ws/voice_dynamic/{session_id}`), `S[...]` state machine, LIRA barge-in, Gemini Live relay | Lower `app.*` modules + `voice_biometrics` |
| `server.py` | Entrypoint | `lifespan` startup/shutdown, HTTP access middleware, CORS, `/static` mount, route registration (`app.router.routes`), `uvicorn.run` | All `app.*` modules |

## End-to-End Runtime Flows

### 1. 32 ms Audio Frame Flow (ESP32 ↔ Gemini Live)
1. **Uplink (`esp32_receive_task`)**: ESP32 sends a 32 ms frame (raw 16 kHz PCM or 4x compressed IMA-ADPCM with 4-byte `<hBB` header). If ADPCM, `decode_ima_adpcm_frame()` decodes it to 16-bit PCM.
2. **Echo-Tail & Voice Gate**: Frames arriving while `S["is_speaking"]` or `loop.time() < S["mute_until"]` are gated (unless `use_aec` is enabled). Accepted frames are RMS-checked (`compute_pcm16_rms`), gain-boosted (`boost_chunk_gain`), and pushed into bounded `audio_queue(maxsize=100)`.
3. **Gemini Forwarder**: Reads `("audio", pcm)` from `audio_queue` and streams to Gemini Live (`session.send_realtime_input`).
4. **Downlink (`gemini_rx_loop` → `send_pcm_paced`)**: Gemini returns 24 kHz PCM, which `SmoothResampler24kTo16k` downsamples to 16 kHz (`OUT_GAIN=0.46`). `send_pcm_paced()` paces `AUDIO_WS_CHUNK_BYTES` (2048 B) frames (or `encode_ima_adpcm_frame()` if `use_adpcm`) to the ESP32 while tracking `S["play_end"]` lead headroom (`MAX_LEAD_S=0.6s`).
5. **Echo-Tail Protection**: At `turn_complete`, `S["mute_until"] = S["play_end"] + POST_PLAYBACK_MUTE_S` (0.6 s, or 0.25 s with AEC) prevents speaker echo from re-triggering the mic.

### 2. `"LIRA"` Barge-In & Suppression Invariant
1. **Trigger**: ESP32 sends `{"type": "interrupt"}` (e.g., wake-word `"LIRA"` detected during playback or pending turn).
2. **State Transition**:
   - If `S["is_speaking"]` or `S["in_tool_call"]`: `S["suppress_output"] = True`, `S["suppress_reason"] = "active"`.
   - Else if `S["turn_pending"]`: `S["suppress_output"] = True`, `S["suppress_reason"] = "pending"`.
   - `S["mute_until"] = 0.0` immediately un-mutes the mic and `("interrupt", None)` flushes stale queued audio.
3. **Resolution**:
   - When `gemini_rx_loop` receives the next `input_transcription` while `suppress_reason == "pending"`, it resets `suppress_output = False` so the new question's reply is not dropped.
   - When the interrupted turn's `turn_complete` arrives, `suppress_output` and `suppress_reason` are cleared atomically.

### 3. Clinical Tool Call Flow
1. Gemini Live emits a `tool_call` (e.g., `load_patient_record(patient_name=...)`).
2. `app/ws_gateway.py` sets `S["in_tool_call"] = True` and dispatches `app/tools.py:run_tool()`.
3. `run_tool()` calls `app/patient_api.py:resolve_patient()` → `async_fetch_patient_list()` (API 1, Redis/RAM TTL) → `match_patients()` → `async_fetch_patient_persona()` (API 2, identity-verified against API 1) → `build_tool_patient_data()` → persists active patient in `app/redis_store.py:set_conversation_state()`.
4. Tool response is returned to Gemini Live, and per-turn token/byte accounting updates `_runtime_metrics` (exposed at `GET /api/token-metrics`).
