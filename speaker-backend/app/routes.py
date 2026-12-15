"""
Layer: HTTP Transport (depends ONLY on lower ``app.*`` modules).
Owns: All 15 REST endpoints (device heartbeat/config, fleet assignment, clinical
      notes, patient roster, token metrics, speaker TTS/volume, legacy ``/api/chat-audio``).
Called by: ``server.py`` (mounted onto FastAPI ``app.router.routes``).
"""

import asyncio
import json
import os
import re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.responses import FileResponse

from app.audio_codec import pcm_to_wav, process_audio_pcm, text_to_pcm_16k
from app.config import (
    DEFAULT_DOCTOR_NAME,
    FALLBACK_LIVE_MODELS,
    FALLBACK_MODELS,
    MAX_TOOL_RECORD_CHARS,
    logger,
)
from app.patient_api import async_fetch_patient_list
from app.prompts import build_doctor_agent_prompt
from app.redis_store import _runtime_metrics
from app.telemetry import (
    ACTIVE_ESP_CONNECTIONS,
    _device_assignments,
    _device_health,
    _load_fleet_speakers,
)
from app.tools import _clinical_notes

router = APIRouter()

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")


# -----------------------------------------------------------------------------
# YSPEAK DEVICE-FACING REST ENDPOINTS (Section 10.6 & Appendix B.4)
# -----------------------------------------------------------------------------
@router.post("/v1/heartbeat")
async def device_heartbeat(payload: dict = Body(...), request: Request = None):
    """
    Heartbeat Telemetry Endpoint:
    Receives periodic telemetry from ESP32-S3 speakers (Appendix B.4).
    """
    device_id = (payload.get("device_id") or "").strip().lower()
    fw = payload.get("fw", "1.0.0")
    applied_cfg = payload.get("applied_config_version", 0)
    rssi = payload.get("rssi", -50)
    ssid = payload.get("ssid", "clinic")
    state = payload.get("state", "standby")
    free_heap = payload.get("free_heap_kb", 0)
    free_psram = payload.get("free_psram_kb", 0)
    uptime = payload.get("uptime_s", 0)

    # Store telemetry in in-memory health map
    _device_health[device_id] = {
        "device_id": device_id,
        "fw": fw,
        "applied_config_version": applied_cfg,
        "rssi": rssi,
        "ssid": ssid,
        "state": state,
        "free_heap_kb": free_heap,
        "free_psram_kb": free_psram,
        "uptime_s": uptime,
        "last_heartbeat_at": datetime.now(timezone.utc).isoformat(),
    }

    # Check if there is an updated config version in assignment registry
    desired_cfg = 7
    if device_id in _device_assignments:
        desired_cfg = _device_assignments[device_id].get("config_version", 7)

    return {
        "desired_config_version": desired_cfg,
        "server_time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "actions": [],
    }


@router.get("/v1/config")
async def get_device_config(request: Request):
    """
    Device Configuration Endpoint:
    Returns current active configuration for the calling device (Section 5.2 / Table 8).
    """
    device_id = request.headers.get("x-device-id", "").strip().lower()

    cfg = _device_assignments.get(device_id, {
        "device_id": device_id or "unknown",
        "mac_address": "unknown",
        "role": "doctor",
        "user_type": "doctor",
        "user_ref": None,
        "persona_key": "doctor_co_pilot_v1",
        "config_version": 7,
        "gateway_url": "wss://speak.yhealth.me/v1/live",
        "voice_name": "Aoede",
        "language_mode": "mirror",
        "language_code": "en-IN",
        "welcome_clip": "welcome_en",
        "volume_pct": 70,
        "mic_gain": 1.4,
        "out_gain": 0.46,
        "vad_silence_ms": 650,
        "idle_standby_s": 120,
    })
    return cfg


@router.post("/api/fleet/assign")
async def assign_device(payload: dict = Body(...)):
    """
    Fleet Reassignment Endpoint:
    Dynamically maps a speaker to a doctor or patient without server restart.
    """
    device_id = (payload.get("device_id") or "").strip().lower()
    role = (payload.get("role") or "doctor").strip().lower()
    user_ref = (payload.get("user_ref") or payload.get("doctor_id") or payload.get("patient_id") or "").strip()
    user_name = payload.get("user_name", "Assigned User")
    clinic = payload.get("clinic", "Clinic")

    if not device_id or not user_ref:
        raise HTTPException(status_code=400, detail="device_id and user_ref are required")

    existing_cfg = _device_assignments.get(device_id, {}).get("config_version", 1)
    new_cfg_version = existing_cfg + 1

    _device_assignments[device_id] = {
        "device_id": device_id,
        "role": role,
        "user_type": role,
        "user_ref": user_ref,
        "user_name": user_name,
        "clinic": clinic,
        "persona_key": f"{role}_v1",
        "config_version": new_cfg_version,
    }

    logger.info(f"🔄 [Fleet Assignment Updated] Speaker {device_id} mapped to Role '{role}' -> ID '{user_ref}' ({user_name})")
    return {
        "success": True,
        "device_id": device_id,
        "role": role,
        "user_ref": user_ref,
        "config_version": new_cfg_version,
    }


@router.get("/")
def read_root(request: Request):
    accept = request.headers.get("accept", "")
    index_file = os.path.join(STATIC_DIR, "index.html")
    if "text/html" in accept and os.path.exists(index_file):
        return FileResponse(index_file)
    return {
        "status": "online",
        "service": "ESP32 Gemini Voice Relay",
        "configured_model": FALLBACK_LIVE_MODELS[0],
        "frontend_url": "/app",
    }


@router.get("/app")
def read_app():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        return FileResponse(index_file)
    return {"error": "Frontend static files not found"}


@router.get("/api/clinical-notes")
async def get_clinical_notes(patient_name: str = None, doctor_id: str = None):
    """Retrieve dictated clinical notes persisted during doctor rounds."""
    if patient_name:
        notes = _clinical_notes.get(patient_name, [])
        return {"patient_name": patient_name, "notes": notes, "count": len(notes)}
    # Flat list sorted newest first
    all_notes = []
    for p_name, notes_list in _clinical_notes.items():
        for note in notes_list:
            if isinstance(note, dict):
                all_notes.append({**note, "patient_name": p_name})
            else:
                all_notes.append({"patient_name": p_name, "note": note, "timestamp": datetime.now().isoformat()})
    all_notes.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    return {"notes": all_notes, "total": len(all_notes)}


@router.get("/api/patients")
async def get_patient_list(doctor_id: str = None):
    """Retrieve the doctor's active patient roster."""
    if not doctor_id:
        return []
    roster = await async_fetch_patient_list(doctor_id)
    result = []
    for p in roster:
        full_name = f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
        if not full_name:
            full_name = p.get("name", "Patient")
        result.append({
            "id": p.get("id"),
            "name": full_name,
            "mobile": p.get("mobile", ""),
        })
    return result


@router.post("/api/clinical-notes")
async def save_clinical_note_api(payload: dict):
    """Save or update clinical notes manually via dashboard or external EHR webhook."""
    p_name = payload.get("patient_name", "").strip()
    content = payload.get("note_content") or payload.get("note", "")
    author = payload.get("author", f"Dr. {DEFAULT_DOCTOR_NAME}")
    category = payload.get("category", "General")
    if not p_name or not content:
        raise HTTPException(status_code=400, detail="patient_name and note_content are required")
    record = {
        "id": str(uuid.uuid4())[:8],
        "note": content,
        "author": author,
        "category": category,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "dashboard_writeback",
    }
    _clinical_notes.setdefault(p_name, []).append(record)
    return {"status": "success", "saved": record}


@router.get("/api/token-metrics")
async def get_token_metrics():
    """Return aggregated token metrics, cost estimation, and optimization efficiency (Document Section 5)."""
    p_tok = _runtime_metrics.get("total_prompt_tokens", 0)
    c_tok = _runtime_metrics.get("total_candidate_tokens", 0)
    turns = _runtime_metrics.get("total_turns", 0)
    total_tok = p_tok + c_tok
    avg_turn = round(total_tok / turns, 1) if turns else 0

    # Pricing estimation (Gemini Live Audio API: ~$0.0000025/input token, ~$0.00004/output audio token)
    cost_usd = round((p_tok * 0.0000025) + (c_tok * 0.00004), 4)
    cost_inr = round(cost_usd * 86.5, 2)  # Conversion to INR

    return {
        "status": "active",
        "total_prompt_tokens": p_tok,
        "total_candidate_tokens": c_tok,
        "total_tokens": total_tok,
        "total_conversation_turns": turns,
        "average_tokens_per_turn": avg_turn,
        "cost_estimation": {
            "currency_usd": f"${cost_usd:.4f}",
            "currency_inr": f"₹{cost_inr:.2f}",
            "cost_per_turn_inr": f"₹{round(cost_inr / turns, 3)}" if turns else "₹0.00",
        },
        "last_turn": _runtime_metrics.get("last_turn_tokens"),
        "optimizations": {
            "persona_slicing": True,
            "streamlined_prompt": True,
            "silence_gating": True,
            "silence_timeout_ms": 750,
            "concise_output_mandate": True,
            "zero_disclaimers_enforced": True,
            "max_patient_record_chars": MAX_TOOL_RECORD_CHARS,
        },
    }


@router.get("/api/active-speakers")
async def get_active_connected_speakers():
    """Returns currently connected hardware WebSockets and their live status."""
    safe_connections = []
    for conn in list(ACTIVE_ESP_CONNECTIONS.values()):
        safe_connections.append({
            "connection_id": conn.get("connection_id"),
            "device_label": conn.get("device_label"),
            "doctor_id": conn.get("doctor_id"),
            "client_ip": conn.get("client_ip"),
            "wifi_ssid": conn.get("wifi_ssid"),
            "wifi_rssi": conn.get("wifi_rssi"),
            "connected_at": conn.get("connected_at"),
            "status": conn.get("status", "online"),
            "wifi_connected": conn.get("wifi_connected", True),
        })
    return {
        "count": len(ACTIVE_ESP_CONNECTIONS),
        "connections": safe_connections,
        "server_time": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/api/speakers")
async def get_speakers_endpoint(role: str = None):
    """Retrieve all ecosystem speakers (filtered optionally by role: 'doctor' or 'patient')."""
    speakers = _load_fleet_speakers()
    if role:
        speakers = [s for s in speakers if s.get("role", "").lower() == role.lower()]
    return {"count": len(speakers), "speakers": speakers}


@router.get("/api/stats")
async def get_ecosystem_stats():
    """Retrieve ecosystem-wide device and patient statistics."""
    speakers = _load_fleet_speakers()
    doctors = [s for s in speakers if s.get("role") == "doctor"]
    patients = [s for s in speakers if s.get("role") == "patient"]
    online = [s for s in speakers if s.get("status") == "online"]
    return {
        "total_speakers": len(speakers),
        "doctor_speakers_count": len(doctors),
        "patient_speakers_count": len(patients),
        "online_count": len(online),
        "total_managed_patients": sum(d.get("active_patients_count", 0) for d in doctors) + len(patients),
    }


@router.post("/api/speakers/{target_id}/speak")
async def trigger_speaker_voice_announcement(target_id: str, payload: dict = Body(default={})):
    """
    Speaks an arbitrary sentence aloud on the physical hardware speaker via WebSocket PCM stream.
    Zero disruption to Gemini Live sessions or sleep/standby logic.
    """
    clean_target = re.sub(r"[^0-9a-fA-F]", "", target_id).lower()
    text = payload.get("message") or payload.get("text") or "Central dashboard ping test."

    target_conn = None
    for cid, conn in list(ACTIVE_ESP_CONNECTIONS.items()):
        dev_label = re.sub(r"[^0-9a-fA-F]", "", str(conn.get("device_label", ""))).lower()
        if (clean_target and (clean_target in dev_label or dev_label in clean_target)) or (target_id.lower() == str(conn.get("device_label", "")).lower()):
            target_conn = conn
            break

    if not target_conn and len(ACTIVE_ESP_CONNECTIONS) == 1:
        target_conn = next(iter(ACTIVE_ESP_CONNECTIONS.values()))

    if not target_conn:
        raise HTTPException(
            status_code=404,
            detail=f"Speaker '{target_id}' has no active audio session (device may be in Standby or Offline)",
        )

    speak_fn = target_conn.get("speak_fn")
    if not speak_fn:
        raise HTTPException(status_code=503, detail="Speaker voice audio pipeline is still initializing")

    # Schedule speech task asynchronously so the caller receives immediate acknowledgement
    asyncio.create_task(speak_fn(text))
    logger.info(f"🔊 Spoken announcement scheduled for '{target_conn.get('device_label')}': '{text[:40]}...'")
    return {
        "status": "spoken",
        "device_label": target_conn.get("device_label"),
        "text": text,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/api/speakers/{target_id}/volume")
async def set_speaker_hardware_volume(target_id: str, payload: dict = Body(default={})):
    """
    Sends real-time volume adjustment down the WebSocket to the physical ESP32 speaker.
    Sets the hardware amplifier gain and visual LED VU meter immediately.
    """
    vol = max(0, min(100, int(payload.get("volume", 75))))
    clean_target = re.sub(r"[^0-9a-fA-F]", "", target_id).lower()

    target_conn = None
    for cid, conn in list(ACTIVE_ESP_CONNECTIONS.items()):
        dev_label = re.sub(r"[^0-9a-fA-F]", "", str(conn.get("device_label", ""))).lower()
        if (clean_target and (clean_target in dev_label or dev_label in clean_target)) or (target_id.lower() == str(conn.get("device_label", "")).lower()):
            target_conn = conn
            break

    if not target_conn and len(ACTIVE_ESP_CONNECTIONS) == 1:
        target_conn = next(iter(ACTIVE_ESP_CONNECTIONS.values()))

    if not target_conn:
        raise HTTPException(
            status_code=404,
            detail=f"Speaker '{target_id}' has no active WebSocket connection",
        )

    ws = target_conn.get("websocket")
    if not ws:
        raise HTTPException(status_code=503, detail="Speaker WebSocket is not ready")

    try:
        await ws.send_text(json.dumps({"type": "set_volume", "volume": vol}))
        logger.info(f"🔊 [HARDWARE_VOLUME] Sent volume={vol}% down WebSocket to '{target_conn.get('device_label')}'")
    except Exception as e:
        logger.warning(f"Error sending volume to speaker: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    return {
        "status": "volume_dispatched",
        "device_label": target_conn.get("device_label"),
        "volume": vol,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ==========================================================
# REST PATH (/api/chat-audio) — not used by the live flow
# ==========================================================
async def call_gemini_api(audio_bytes: bytes, mime_type: str = "audio/wav") -> dict:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or api_key == "YOUR_GEMINI_API_KEY_HERE":
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY not set in .env")

    # This legacy HTTP endpoint has no selected patient ID. Never attach the
    # first roster patient's persona implicitly; only the live tool flow can
    # establish an explicit, verified active-patient selection.
    persona_str, patient_name = "", None

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    doctor_prompt = build_doctor_agent_prompt(patient_name=patient_name, persona_str=persona_str)
    system_instruction = (
        f"{doctor_prompt}\n\n"
        "FORMATTING & MOOD PERCEPTION:\n"
        "Analyze both the spoken content AND the tone of the user's voice.\n"
        "Determine user_emotion (`happy`, `anxious`, `concerned`, `pain`, `neutral`, `curious`).\n"
        "Determine response_mood (`celebratory`, `calm_reassuring`, `empathetic_gentle`, `warm_clinical`).\n"
        "Respond STRICTLY in valid JSON:\n"
        '{"transcription": "<exact transcribed question>", "user_emotion": "<emotion>", '
        '"response_mood": "<mood>", "answer": "<concise 1-2 sentence direct clinical response, zero extraneous info>"}\n'
    )
    user_prompt = "Listen to the spoken audio, transcribe it, determine response_mood, and answer in JSON."

    for model_name in dict.fromkeys(FALLBACK_MODELS):
        try:
            logger.info(f"Sending {len(audio_bytes)} bytes audio to '{model_name}'...")
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=[types.Part.from_bytes(data=audio_bytes, mime_type=mime_type), user_prompt],
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.2,
                    response_mime_type="application/json",
                ),
            )
            if response.text:
                raw = response.text.strip()
                if raw.startswith("```json"):
                    raw = raw[7:]
                if raw.endswith("```"):
                    raw = raw[:-3]
                raw = raw.strip()
                try:
                    res = json.loads(raw)
                    t = (res.get("transcription") or "").strip().lower()
                    if t in ("", "[unclear]", "[inaudible]", "noise", "thank you", "sound", "voice query"):
                        res["answer"] = "I didn't quite catch that. Could you please speak clearly?"
                        res["response_mood"] = "empathetic_gentle"
                    return res
                except Exception:
                    return {
                        "transcription": "Voice Query",
                        "user_emotion": "neutral",
                        "response_mood": "warm_clinical",
                        "answer": raw,
                    }
        except Exception as e:
            logger.warning(f"Model '{model_name}' failed: {e}. Trying next...")
            await asyncio.sleep(0.3)

    logger.error("All Gemini model attempts failed!")
    return {
        "transcription": "Error",
        "user_emotion": "concerned",
        "response_mood": "empathetic_gentle",
        "answer": "I didn't catch that. Could you please repeat and speak clearly?",
    }


@router.post("/api/chat-audio")
async def chat_audio(request: Request):
    body = await request.body()
    if not body or len(body) < 100:
        raise HTTPException(status_code=400, detail="Audio body too short")
    pcm_payload = body[44:] if body.startswith(b"RIFF") else body
    wav_bytes = pcm_to_wav(process_audio_pcm(pcm_payload))

    gemini_res = await call_gemini_api(wav_bytes, mime_type="audio/wav")
    answer_text = gemini_res.get("answer", "I'm here to help you.")
    mood = gemini_res.get("response_mood", "warm_clinical")
    pcm_out = await text_to_pcm_16k(answer_text, mood=mood)

    lower = answer_text.lower()
    vol = None
    if "mute" in lower:
        vol = "0"
    elif "increase volume" in lower or "volume up" in lower or "louder" in lower:
        vol = "85"
    elif "lower volume" in lower or "volume down" in lower or "softer" in lower:
        vol = "35"

    headers = {
        "X-Gemini-Text": answer_text.replace("\n", " ").encode("ascii", "ignore").decode("ascii"),
        "X-Response-Mood": mood,
    }
    if vol:
        headers["X-Set-Volume"] = vol
    return Response(content=pcm_out, media_type="application/octet-stream", headers=headers)
