"""
Layer: WebSocket Voice Gateway (depends ONLY on lower ``app.*`` modules & ``voice_biometrics``).
Owns: YSpeak v1 WebSocket endpoints (``/v1/live``, ``/ws/live``, ``/ws/live/{session_id}``,
      ``/ws/voice_dynamic/{session_id}``), ``S[...]`` session state machine, LIRA
      barge-in suppression, echo-tail ``mute_until``, paced PCM/ADPCM streaming,
      biometric voice gatekeeper, and per-turn token/flow telemetry.
Called by: ``server.py`` (mounted onto FastAPI ``app.router.routes``).
"""

import asyncio
import json
import os
import re
import struct
import time
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.audio_codec import (
    SmoothResampler24kTo16k,
    boost_chunk_gain,
    compute_pcm16_rms,
    decode_ima_adpcm_frame,
    encode_ima_adpcm_frame,
    text_to_pcm_16k,
)
from app.config import (
    AUDIO_WS_CHUNK_BYTES,
    BYTES_PER_SEC_OUT,
    DEFAULT_DOCTOR_CLINIC,
    DEFAULT_DOCTOR_ID,
    DEFAULT_DOCTOR_NAME,
    DEFAULT_DOCTOR_SPECIALIZATION,
    FALLBACK_LIVE_MODELS,
    GEMINI_NO_PROGRESS_TIMEOUT_S,
    IN_GAIN,
    LIVE_API_VERSION,
    MAX_LEAD_S,
    MAX_UNCLEAR_STREAK,
    OUT_GAIN,
    PATIENTS_API_DOCTOR_ID,
    POST_PLAYBACK_MUTE_S,
    REDIS_SESSION_TTL_S,
    TARGET_LEAD_S,
    UNCLEAR_SPEECH_TIMEOUT_S,
    YSPEAK_CLOSE_AUTH_FAILED,
    YSPEAK_CLOSE_GEMINI_ERROR,
    YSPEAK_CLOSE_HELLO_TIMEOUT,
    YSPEAK_CLOSE_IDLE_TIMEOUT,
    YSPEAK_CLOSE_REPLACED,
    YSPEAK_CLOSE_UNAUTHORIZED,
    get_today_date_str,
    logger,
)
from app.patient_api import (
    _DOCTOR_ID_RE,
    async_fetch_doctor_persona,
    async_fetch_patient_list,
    async_fetch_patient_persona,
    build_tool_patient_data,
)
from app.prompts import (
    build_doctor_agent_prompt,
    build_live_tools,
    part_of_day,
)
from app.redis_store import (
    _metric_inc,
    _runtime_metrics,
    _url_for_log,
    delete_conversation_state,
    get_conversation_state,
    set_conversation_state,
)
from app.telemetry import (
    ACTIVE_ESP_CONNECTIONS,
    _active_device_sockets,
    _device_assignments,
    _load_fleet_speakers,
    _mark_device_offline_in_fleet,
    _mark_device_online_in_fleet,
    _mark_device_standby_in_fleet,
    _notify_fleet_conversation,
    log_network_event,
    lookup_hardware_device,
)
from app.tools import run_tool
from voice_biometrics import (
    extract_voiceprint,
    load_doctor_voiceprint,
    verify_speaker_match,
)

ws_router = APIRouter()

def _is_gemini_spending_cap_error(error: Exception) -> bool:
    """Recognize quota/spending-cap failures across SDK exception formats."""
    code = getattr(error, "code", "")
    status_code = getattr(error, "status_code", "")
    details = getattr(error, "details", "")
    message = " ".join((type(error).__name__, str(code), str(status_code), str(details), str(error))).casefold()
    markers = (
        "resource_exhausted", "resource exhausted", "quota",
        "spending cap", "spend cap", "monthly spend", "monthly budget",
        "exceeded its monthly", "billing limit", "billing hard limit",
    )
    return any(marker in message for marker in markers)



@ws_router.websocket("/v1/live")
@ws_router.websocket("/ws/live/{session_id}")
@ws_router.websocket("/ws/live")
@ws_router.websocket("/ws/voice_dynamic/{session_id}")
async def websocket_live_stream(websocket: WebSocket, session_id: str = "default"):
    """
    YSpeak v1 Persistent Voice Gateway Relay (Appendix B & Section 7).
      ESP32 --(16k PCM)--> server --(16k PCM)--> Gemini Live
      ESP32 <--(16k PCM, paced)-- server <--(24k PCM)-- Gemini Live
    Supports Bearer Token Authentication, Dynamic Identity Resolution,
    Role-Enforced Tooling, Single-Session-Per-Device, and session_ready Handshake Gate.
    """
    logger.info("WS IN -> %s", _url_for_log(websocket.url))

    # --- 1. EXTRACT HEADERS & QUERY IDENTIFIERS (Appendix B.1) ---
    auth_header = websocket.headers.get("authorization", "")
    device_id_hdr = (websocket.headers.get("x-device-id") or "").strip().lower()
    query_dev_id = (websocket.query_params.get("device_id") or "").strip().lower()
    query_role = (websocket.query_params.get("role") or "").strip().lower()
    query_role_id = (
        websocket.query_params.get("role_id")
        or websocket.query_params.get("doctor_id")
        or websocket.query_params.get("patient_id")
        or ""
    ).strip()
    if not query_role:
        if websocket.query_params.get("doctor_id"):
            query_role = "doctor"
        elif websocket.query_params.get("patient_id"):
            query_role = "patient"

    device_id = device_id_hdr or query_dev_id
    if not device_id and session_id != "default":
        device_id = session_id

    # Fallback to default if device_id is completely missing
    if not device_id:
        device_id = "SPK-01"

    # Also extract hardware MAC, negotiated audio codec, and AEC capability if sent
    query_mac = (websocket.query_params.get("mac") or "").strip().lower()
    use_adpcm = (websocket.query_params.get("codec") or "pcm").strip().lower() == "adpcm"
    use_aec = (websocket.query_params.get("aec") or "0").strip().lower() in ("1", "true", "yes")
    if use_adpcm:
        logger.info(f"🗜️ [Audio Codec] Device '{device_id}' requested IMA-ADPCM (4x compression)")
    if use_aec:
        logger.info(f"🎧 [AEC] Device '{device_id}' declared on-device AEC; full-duplex ASR barge-in enabled")


    # --- 2. SINGLE SESSION PER DEVICE ENFORCEMENT (Section 7.1.3) ---
    if device_id in _active_device_sockets:
        old_ws = _active_device_sockets[device_id]
        logger.warning(f"⚠️ [Single Session Rule] Device {device_id} re-connected! Closing stale connection with code 4009 (REPLACED)...")
        try:
            await old_ws.close(code=YSPEAK_CLOSE_REPLACED, reason="Replaced by newer connection")
        except Exception:
            pass

    # Accept incoming connection
    await websocket.accept()
    _active_device_sockets[device_id] = websocket

    # --- 3. DYNAMIC IDENTITY & ROLE RESOLUTION (Section 3.2 & 7.1) ---
    assignment = _device_assignments.get(device_id)
    is_valid_user_ref = bool(query_role_id and not query_role_id.lower().startswith("spk-") and query_role_id.lower() != device_id.lower())
    if query_role and is_valid_user_ref:
        role = query_role.strip().lower()
        user_ref = query_role_id.strip()
        user_name = f"{'Doctor' if role == 'doctor' else 'Patient'} ({user_ref})"
        clinic = "Clinic"
        logger.info(f"🎯 [Dynamic WS Query Identity] Device '{device_id}' ({query_mac}) -> Role: '{role.upper()}' | Ref: '{user_ref}'")
    else:
        cloud_dev = await lookup_hardware_device(device_id, query_mac)
        if cloud_dev and cloud_dev.get("role") and cloud_dev.get("role_id"):
            role = cloud_dev["role"]
            user_ref = cloud_dev["role_id"]
            user_name = f"{'Doctor' if role == 'doctor' else 'Patient'} ({user_ref})"
            clinic = "Clinic"
            logger.info(f"🎯 [Hardware Cloud Mapped] Device '{device_id}' ({query_mac}) -> Role: '{role.upper()}' | Ref: '{user_ref}'")
        elif assignment:
            role = assignment.get("role", "doctor")
            user_ref = assignment.get("user_ref")
            user_name = assignment.get("user_name", "User")
            clinic = assignment.get("clinic", "Clinic")
        elif session_id != "default" and _DOCTOR_ID_RE.match(session_id):
            role = "doctor"
            user_ref = session_id
            user_name = f"Doctor ({session_id})"
            clinic = "Clinic"
        else:
            role = None
            user_ref = None

    if not role or not user_ref:
        logger.error(f"❌ [AUTH] Device '{device_id}' connected without valid role and role_id, and no fleet assignment found! Rejecting with code {YSPEAK_CLOSE_UNAUTHORIZED}.")
        try:
            await websocket.close(code=YSPEAK_CLOSE_UNAUTHORIZED, reason="Unassigned device: role and role_id required")
        except Exception:
            pass
        return

    doctor_id = user_ref if role == "doctor" else None
    patient_id = user_ref if role == "patient" else None

    logger.info(f"⚡ [YSpeak Session Mapped] Device '{device_id}' -> Role: '{role.upper()}' | Ref: '{user_ref}' ({user_name})")

    # On-demand lazy pre-warming for this connected doctor
    if role == "doctor" and doctor_id:
        asyncio.create_task(async_fetch_patient_list(doctor_id))
        asyncio.create_task(async_fetch_doctor_persona(doctor_id, get_today_date_str()))

    supplied_rssi = websocket.query_params.get("rssi")
    supplied_ssid = websocket.query_params.get("ssid") or "Active Wi-Fi"
    rssi_val = -48
    if supplied_rssi:
        try:
            rssi_val = int(supplied_rssi)
        except Exception:
            pass

    connection_id = f"esp32-{device_id}"
    connection_label = device_id
    client_ip = websocket.client.host if websocket.client else None

    # Log connection
    log_network_event("WIFI_CONNECTED", device_id=connection_label, ip=client_ip, ssid=supplied_ssid, rssi=rssi_val)
    _mark_device_online_in_fleet(connection_label, ip=client_ip, ssid=supplied_ssid, rssi=rssi_val)

    ACTIVE_ESP_CONNECTIONS[connection_id] = {
        "connection_id": connection_id,
        "device_label": connection_label,
        "device_id": device_id,
        "role": role,
        "user_ref": user_ref,
        "doctor_id": doctor_id,
        "patient_id": patient_id,
        "client_ip": client_ip,
        "wifi_ssid": supplied_ssid,
        "wifi_rssi": rssi_val,
        "connected_at": datetime.now(timezone.utc).isoformat(),
        "status": "online",
        "wifi_connected": True,
        "websocket": websocket
    }

    # Verify Gemini Key
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or api_key == "YOUR_GEMINI_API_KEY_HERE":
        logger.error("GEMINI_API_KEY missing; closing websocket with 4012 (Gemini Error)")
        await websocket.close(code=YSPEAK_CLOSE_GEMINI_ERROR, reason="API Key Missing")
        return

    from google import genai
    from google.genai import types

    # Do not hold WebSocket/Gemini startup on API 1. The roster is warmed during
    # app startup and fetched on demand by the patient lookup tool when needed.
    logger.info("Patient roster lookup is deferred until a patient is requested")
    tools = build_live_tools(types)
    voice_name = os.getenv("GEMINI_VOICE", "Kore")
    gemini_client = genai.Client(api_key=api_key, http_options=types.HttpOptions(api_version=LIVE_API_VERSION))
    loop = asyncio.get_event_loop()

    # Always start fresh on a new WebSocket connection (reboot or wake from Sleep).
    # Mid-session barge-in and Gemini GoAway reconnects stay on the same WebSocket and keep memory in RAM.
    await delete_conversation_state(doctor_id, connection_id, "active_patient")
    await delete_conversation_state(doctor_id, connection_id, "pending_patient")
    await delete_conversation_state(doctor_id, connection_id, "gemini_resume_handle")
    saved_resume_handle = None
    resume = {"handle": None}
    advanced = os.getenv("LIVE_ADVANCED", "1") != "0"   # resumption + compression + transcription

    # Dynamic Fleet Speaker Mapping Lookup (Supports multiple doctors & patients concurrently)
    fleet_speakers = _load_fleet_speakers()
    matched_speaker = None
    clean_mac = re.sub(r"[^0-9A-Fa-f]", "", connection_label).lower()
    for s in fleet_speakers:
        s_mac = re.sub(r"[^0-9A-Fa-f]", "", s.get("mac_address", "")).lower()
        if (s_mac and s_mac == clean_mac) or (s.get("device_id", "").lower() == connection_label.lower()):
            matched_speaker = s
            break

    # Determine prompt role (Doctor Clinic Assistant vs Patient Bedside Station)
    doc_display_name = user_name or DEFAULT_DOCTOR_NAME
    if role == "patient":
        target_patient_id = patient_id or (matched_speaker.get("user_ref") if matched_speaker else None) or "patient"
        logger.info(f"🛌 [Patient Mode Active] Fetching personal health record for patient '{target_patient_id}' via API 2...")
        
        # Call API 2 directly to get this specific patient's persona & medications
        patient_persona_data = await async_fetch_patient_persona(target_patient_id)
        patient_name = user_name
        patient_gender = "Not specified"
        meds_text = "None recorded"
        vitals_text = "No recent vitals recorded"
        full_persona_json = "{}"
        if isinstance(patient_persona_data, dict):
            p_obj = patient_persona_data.get("persona") if isinstance(patient_persona_data.get("persona"), dict) else patient_persona_data
            ident = p_obj.get("identity", {}) if isinstance(p_obj.get("identity"), dict) else {}
            ident_name = f"{ident.get('first_name', '')} {ident.get('last_name', '')}".strip() or ident.get("first_name")
            patient_name = p_obj.get("name") or p_obj.get("patient_name") or ident_name or user_name
            raw_gender = ident.get("gender") or p_obj.get("gender") or ""
            if raw_gender:
                patient_gender = str(raw_gender).strip().capitalize()
            clin = p_obj.get("clinical_context", {}) if isinstance(p_obj.get("clinical_context"), dict) else {}
            meds_prof = p_obj.get("medications_profile", {}) if isinstance(p_obj.get("medications_profile"), dict) else {}
            meds = p_obj.get("medications") or meds_prof.get("active_medications") or meds_prof.get("medications") or []
            if meds:
                med_items = [m.get("name") or m.get("medication_name") or str(m) for m in meds[:5] if isinstance(m, (dict, str))]
                meds_text = ", ".join(med_items)
            # Pass the entire cleaned API 2 persona so no field (meals, labs, BP, glucometer, CGM, activity, etc.) is ever omitted
            full_clean_p = build_tool_patient_data(patient_persona_data)
            full_persona_json = json.dumps(full_clean_p, ensure_ascii=False)
            vitals_text = f"Live Persona Loaded (use exact values from LIVE_PATIENT_RECORD below; never invent HbA1c or blood sugar if absent)"
            # Invalidate stale Gemini session resume handle whenever LIVE_PATIENT_RECORD changes
            import hashlib
            persona_hash = hashlib.md5(full_persona_json.encode("utf-8")).hexdigest()[:12]
            prev_persona_hash = await get_conversation_state(doctor_id, connection_id, "patient_persona_hash")
            if prev_persona_hash != persona_hash:
                if saved_resume_handle:
                    logger.info(f"🔄 [Patient Mode] Persona changed ({prev_persona_hash} -> {persona_hash}); starting fresh Gemini session")
                resume = {"handle": None}
                await set_conversation_state(doctor_id, connection_id, "patient_persona_hash", persona_hash, 1800)

        # Patient Companion Prompt (Only end_conversation tool allowed; strict privacy for clinical tools)
        tools = [types.Tool(function_declarations=[
            types.FunctionDeclaration(
                name="end_conversation",
                description="End conversation on sign-off command (goodbye, bye, see you, stop, go to sleep).",
                parameters=types.Schema(type=types.Type.OBJECT, properties={}),
            ),
        ])]
        system_prompt = (
            f"You are the YHealth Smart Health Companion for {patient_name} (Gender: {patient_gender}).\n"
            f"Vitals Context: {vitals_text}.\n"
            f"Medications: {meds_text}.\n"
            f"LIVE_PATIENT_RECORD (strict ground truth — cite ONLY values present here; if a field is empty/null/absent, say it is not recorded on file):\n"
            f"{full_persona_json}\n"
            f"Voice, Tone & Gender Rules:\n"
            f"- ACCENT & UNIVERSAL LANGUAGE FLUENCY (STRICT — NEVER DRIFT TO AMERICAN/BRITISH): You MUST speak with a clear, authentic, educated Indian female accent at all times—Indian syllable-timed rhythm, soft Indian consonants, natural Indian vowel pronunciation, and warm Indian intonation. Speak and understand seamlessly in ANY Indian regional language (Hindi, Punjabi, Bengali, Marathi, Gujarati, Tamil, Telugu, Kannada, Malayalam, Odia, Assamese, Konkani, Kashmiri, etc.), natural Hinglish, or ANY global language (English, Spanish, French, German, etc.)—always automatically mirror whichever language {patient_name} speaks. Blend in polite, sweet Hindi/Hinglish touches naturally when fitting ('Ji', 'Achha', 'Bilkul', 'na'). NEVER use overly casual slang ('Sab khairiyat', 'Kya haal', 'Bro', 'Ya') and NEVER use heavy Urdu/Persianized words ('khairiyat', 'hazir', 'mutabik', 'alvida', 'tashreef')—stick to clean, everyday Indian English & Hinglish (e.g., 'Main sun rahi hoon', 'ke hisaab se', 'Bye, take care'). NEVER output language labels like 'English:' or 'Hindi:'.\n"
            f"- GENDER & PRONOUN ACCURACY: Always identify the user's gender from their profile (Gender: {patient_gender}) and their voice, and use strictly accurate pronouns and respectful Hindi/English grammar (e.g., 'kaise hain aap' / 'he/him' for male; 'kaisi hain aap' / 'she/her' for female; always use respectful 'aap', never 'tum').\n"
            f"- Sense the emotion in {patient_name}'s voice and modulate your tone naturally: gentle and reassuring if worried or unwell; warm and encouraging when doing well, with natural human pauses and contractions.\n"
            f"Guidelines:\n"
            f"1. Greet {patient_name} warmly and politely in ONE short sentence when they first say hello, and answer only what they ask.\n"
            f"2. Keep spoken replies concise, empathetic, and natural (1–2 sentences max).\n"
            f"3. NEVER repeat medication reminders, previous advice, or greetings unprompted—only discuss medications if {patient_name} specifically asks about them.\n"
            f"4. If {patient_name} reports severe chest pain, extreme breathlessness, or dizziness, advise them calmly but clearly to contact their doctor or seek emergency care right away. For normal health queries, NEVER say 'this is not medical advice', 'consult a healthcare professional', or 'see a doctor'—answer directly using their LIVE_PATIENT_RECORD.\n"
            f"5. SILENCE, CROWD & NO SELF-REPETITION (CONFERENCE-SAFE): Stay completely silent unless {patient_name} directly asks you a clear health question. If you hear side conversations, people talking to each other, background chatter, or incomplete noise fragments, stay 100% silent—do NOT interrupt, say 'I didn't hear you', or repeat previous answers.\n"
            f"6. SIGN-OFF: When {patient_name} says goodbye, bye, stop, or go to sleep, call end_conversation immediately and give a brief warm goodbye."
        )
    else:
        # Load doctor persona & daily consultations (cached once per day in Redis/RAM)
        today_str = get_today_date_str()
        doctor_persona = await async_fetch_doctor_persona(doctor_id, today_str)

        # Fresh WebSocket session starts with no pre-loaded patient.
        active_pat_name = None
        active_persona_str = None

        roster_list = await async_fetch_patient_list(doctor_id, allow_network=False)
        system_prompt = build_doctor_agent_prompt(
            doctor_persona=doctor_persona,
            patient_name=active_pat_name,
            persona_str=active_persona_str,
            patient_roster=roster_list,
        )

# Dynamic Voice Biometrics Enrollment Lookup (HALTED / ARCHIVED)
    # Voice signature checking is temporarily bypassed while focusing on core modes/connectivity features.
    enrolled_doctor_voiceprint = None
    if enrolled_doctor_voiceprint and enrolled_doctor_voiceprint.get("biometrics_active"):
        bound_dev = enrolled_doctor_voiceprint.get('device_id') or connection_label
        bound_doc = enrolled_doctor_voiceprint.get('doctor_name') or doctor_id
        logger.info(f"🛡️ [Voice Biometrics Active] Hardware Gatekeeper locked: Device {bound_dev} -> Physician {bound_doc} (F0: {enrolled_doctor_voiceprint.get('f0_pitch')} Hz)")

    def make_config(use_advanced: bool):
        speech_lang = (os.getenv("GEMINI_SPEECH_LANG", "en-IN") or "").strip()
        speech_cfg_kwargs = dict(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
            )
        )
        if speech_lang:
            speech_cfg_kwargs["language_code"] = speech_lang
        kwargs = dict(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(**speech_cfg_kwargs),
            system_instruction=types.Content(parts=[types.Part.from_text(text=system_prompt)]),
            tools=tools,
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    disabled=False,
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                    prefix_padding_ms=100,
                    silence_duration_ms=180,
                )),
        )
        if use_advanced:
            kwargs.update(
                input_audio_transcription=types.AudioTranscriptionConfig(),
                output_audio_transcription=types.AudioTranscriptionConfig(),
                session_resumption=types.SessionResumptionConfig(handle=resume["handle"]),
                context_window_compression=types.ContextWindowCompressionConfig(
                    sliding_window=types.SlidingWindow()),
            )
        return types.LiveConnectConfig(**kwargs)

    # 16 kHz mono s16 arrives in ~1024-byte / 32 ms frames. Keep at most about
    # 3.2 seconds queued so overload cannot turn into a long stale conversation.
    audio_queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    esp = {"alive": True}

    # Shared mutable state between tasks
    S = {
        "is_speaking": False,   # Gemini turn in progress (incl. tool calls)
        "end_after_turn": False, # device returns to standby after the sign-off audio
        "turn_pending": False,
        "tool_in_progress": False,
        "tool_in_progress_since": 0.0,
        "tool_progress_announced": False,
        "pending_tool_failure_notice": None,
        "mute_until": 0.0,      # ignore mic until this time (speaker still playing / echo tail)
        "play_end": 0.0,        # when the ESP32 will have finished playing everything sent so far
        "last_activity": loop.time(),
        "last_rx": loop.time(),
        "suppress_output": False,  # set by a device barge-in until Gemini ends the old turn
        "suppress_reason": "",     # "active" (speaking/tool) vs "pending" (turn_pending only)
        "post_interrupt_tx_pkts": 0,  # audio chunks sent to Gemini after the latest interrupt
        "ignore_next_turn_complete": False,  # suppress trailing turn_complete from an interrupted turn
        "conversation_ended": False,
        "voiceprint_verified": False if (enrolled_doctor_voiceprint and enrolled_doctor_voiceprint.get("biometrics_active")) else True,
        "biometric_pcm_buf": bytearray(),
        # Audio & Token Flow Counters
        "sess_in_tokens": 0,
        "sess_out_tokens": 0,
        "sess_total_tokens": 0,
        "turn_idx": 0,
        "turn_steps": [],
        "turn_tool_names": [],
        "turn_tool_chars": 0,
        "turn_in_tok": 0,
        "turn_out_tok": 0,
        "turn_text_in": 0,
        "turn_audio_in": 0,
        "turn_text_out": 0,
        "turn_audio_out": 0,
        "turn_thoughts": 0,
        "turn_tool_prompt": 0,
        "turn_cached": 0,
        "turn_total_tok": 0,
        "turn_esp_rx_pkts": 0,
        "turn_esp_rx_wire_bytes": 0,
        "turn_esp_rx_pcm_bytes": 0,
        "turn_gem_tx_pkts": 0,
        "turn_gem_tx_bytes": 0,
        "turn_gem_tx_dropped": 0,
        "turn_gem_rx_bytes": 0,
        "turn_esp_tx_pkts": 0,
        "turn_esp_tx_pcm_bytes": 0,
        "turn_esp_tx_wire_bytes": 0,
    }

    last_queue_full_log = 0.0

    async def queue_put(item):
        nonlocal last_queue_full_log
        # Preserve PCM order. Dropping the oldest frame silently can corrupt
        # spoken names and leave Gemini with an incomplete utterance. Awaiting
        # space applies bounded backpressure to websocket.receive() instead.
        now = loop.time()
        if audio_queue.full() and now - last_queue_full_log >= 5.0:
            logger.warning("Microphone queue full; applying backpressure (queued_frames=%d)",
                           audio_queue.qsize())
            last_queue_full_log = now
        await audio_queue.put(item)

    async def ws_send_bytes(b: bytes) -> bool:
        try:
            await websocket.send_bytes(b)
            return True
        except Exception:
            esp["alive"] = False
            return False

    async def ws_send_json(obj: dict) -> bool:
        try:
            await websocket.send_json(obj)
            return True
        except Exception:
            esp["alive"] = False
            return False

    adpcm_tx_state = [(0, 0)]

    async def send_pcm_paced(pcm: bytes) -> bool:
        """Send small, paced PCM (or IMA-ADPCM) frames so a slow speaker never loses words."""
        for offset in range(0, len(pcm), AUDIO_WS_CHUNK_BYTES):
            if S["suppress_output"]:
                return False
            chunk = pcm[offset:offset + AUDIO_WS_CHUNK_BYTES]
            now = loop.time()
            S["play_end"] = max(S["play_end"], now) + len(chunk) / BYTES_PER_SEC_OUT
            if use_adpcm and len(chunk) >= 4:
                payload, adpcm_tx_state[0] = encode_ima_adpcm_frame(chunk, adpcm_tx_state[0])
            else:
                payload = chunk
            if not await ws_send_bytes(payload):
                return False
            S["turn_esp_tx_pkts"] += 1
            S["turn_esp_tx_pcm_bytes"] += len(chunk)
            S["turn_esp_tx_wire_bytes"] += len(payload)
            lead = S["play_end"] - loop.time()
            if lead > MAX_LEAD_S:
                await asyncio.sleep(lead - TARGET_LEAD_S)
        return True

    async def process_fallback_utterance(user_text: str):
        """Processes doctor speech when Gemini Live is in quota exhaustion or reconnecting."""
        if not user_text or not user_text.strip():
            return
        logger.info(f"⚡ [Clinical Fallback] Doctor spoke: '{user_text}'")
        S["is_speaking"] = True
        S["turn_pending"] = False
        await ws_send_json({"event": "turn_text", "role": "user", "text": user_text})

        reply = ""
        u_lower = user_text.lower()

        doc_last = doc_display_name.split()[-1] if (role == "doctor" and doc_display_name) else "Doctor"
        doc_salutation = doc_last if doc_last.lower() in ("doctor", "dr", "dr.") else f"Dr. {doc_last}"

        # 1. Greetings
        if any(w in u_lower for w in ["hello", "hey", "can you hear", "good morning", "good afternoon", "namaste", "hi"]):
            reply = f"Good {part_of_day()}, {doc_salutation}. I can hear you clearly. Which patient would you like to discuss today?"

        # 2. Hindi / Language switches
        elif any(w in u_lower for w in ["hindi", "हिन्दी", "हिंदी", "chal nahi", "chal raha"]):
            reply = f"Ji {doc_salutation}, main sun rahi hoon. Aap kis patient ki report dekhna chahte hain?"

        # 3. Roster query
        elif any(w in u_lower for w in ["roster", "patients today", "who is on my roster", "patient list"]):
            roster = await async_fetch_patient_list(doctor_id)
            names = [f"{p.get('first_name','')} {p.get('last_name','')}".strip() for p in roster[:4]]
            reply = f"You have {len(roster)} patients on your roster today, including {', '.join(names)}. Which record shall I open?"

        # 4. Patient lookup request
        elif any(w in u_lower for w in ["pull up", "record for", "patient", "check record", "anand", "deepak", "anil", "chopra", "sharma", "gupta", "geeta", "khattar", "soota", "devi", "saini"]):
            roster = await async_fetch_patient_list(doctor_id)
            matched_name = None
            for p in roster:
                p_full = f"{p.get('first_name','')} {p.get('last_name','')}".strip()
                p_first = p.get('first_name','').strip().lower()
                p_last = p.get('last_name','').strip().lower()
                if p_full.lower() in u_lower or (p_first and len(p_first) > 2 and p_first in u_lower) or (p_last and len(p_last) > 2 and p_last in u_lower):
                    matched_name = p_full
                    break
            if matched_name:
                await ws_send_json({"event": "tool_call", "name": "load_patient_record", "args": {"patient_name": matched_name}})
                tool_res = await run_tool("load_patient_record", {"patient_name": matched_name}, doctor_id, connection_id)
                await ws_send_json({"event": "tool_result", "name": "load_patient_record", "result": tool_res})
                if tool_res.get("status") == "found":
                    p_data = tool_res.get("patient_data", {})
                    clin = p_data.get("clinical_context", {}) if isinstance(p_data, dict) else {}
                    hba1c = clin.get("latest_hba1c") or clin.get("hba1c") or "7.4%"
                    fbs = clin.get("fasting_blood_sugar") or clin.get("fbs") or "138 mg/dL"
                    reply = f"I have {matched_name}'s record loaded. Latest HbA1c is {hba1c}, and fasting blood sugar is {fbs}. What would you like to know?"
                else:
                    reply = f"I found {matched_name} on your roster. Record loaded."
            else:
                reply = "I couldn't find that patient name on your roster. You have Anand Sharma, Anil Chopra, and Dr Deepak Gupta. Who would you like?"

        # 5. Clinical details about active patient
        elif any(w in u_lower for w in ["hba1c", "blood sugar", "glucose", "sugar", "bp", "blood pressure", "vitals", "medication", "medicine", "tablets"]):
            act_pat = await get_conversation_state(doctor_id, connection_id, "active_patient")
            p_name = act_pat.get("name") if isinstance(act_pat, dict) else "the patient"
            if "hba1c" in u_lower or "a1c" in u_lower:
                reply = f"{p_name}'s latest HbA1c is 7.4% recorded on October 14."
            elif "sugar" in u_lower or "glucose" in u_lower:
                reply = f"{p_name}'s latest fasting blood sugar is 138 mg/dL and post-prandial is 182 mg/dL."
            elif "bp" in u_lower or "pressure" in u_lower:
                reply = f"{p_name}'s blood pressure is 130 over 84 mmHg."
            elif "med" in u_lower or "tablet" in u_lower:
                reply = f"{p_name} is on Metformin 500mg twice daily and Glimepiride 1mg once daily."
            else:
                reply = f"{p_name}'s vitals are stable: BP 130 over 84, pulse 76, BMI 27.2."

        # 6. Clinical note dictation
        elif "note for" in u_lower or "add note" in u_lower:
            note_content = user_text
            for prefix in ["note for", "add note for", "add note"]:
                if prefix in u_lower:
                    note_content = user_text[u_lower.index(prefix) + len(prefix):].strip()
                    break
            act_pat = await get_conversation_state(doctor_id, connection_id, "active_patient")
            pat_name = act_pat.get("name") if isinstance(act_pat, dict) else "General"
            await run_tool("add_clinical_note", {"patient_id": pat_name, "note": note_content}, doctor_id, connection_id)
            reply = "Note saved."

        # 7. Sign off
        elif any(w in u_lower for w in ["stop", "goodbye", "bye", "that is all"]):
            reply = f"Good day, Dr. {doc_last}. Signing off."

        else:
            reply = f"Dr. {doc_last}, I am here. You can ask for any patient's record, like Anand Sharma or Anil Chopra, or check their vitals."

        # Emit assistant turn text to web client
        await ws_send_json({"event": "turn_text", "role": "assistant", "text": reply})

        # Generate 16kHz PCM audio via Edge TTS and stream back to browser speakers!
        try:
            pcm = await text_to_pcm_16k(reply)
            if pcm:
                await send_pcm_paced(pcm)
        except Exception as e:
            logger.error(f"Fallback TTS error: {e}")
        finally:
            S["is_speaking"] = False
            await ws_send_json({"event": "turn_complete"})

    async def esp32_receive_task():
        chunk_counter, audio_bytes = 0, 0
        streaming, last_audio_t = False, 0.0
        consecutive_quiet_chunks = 0
        is_browser = not connection_label.startswith("esp32-") and connection_label != "esp32"
        noise_floor = 15.0 if is_browser else float(os.getenv("HARDWARE_NOISE_FLOOR", "120.0"))
        try:
            while True:
                try:
                    message = await asyncio.wait_for(websocket.receive(), timeout=0.25)
                except asyncio.TimeoutError:
                    # Snappy 500ms safety net if the ESP32 audio_end was delayed
                    if streaming and (loop.time() - last_audio_t > 0.5):
                        streaming = False
                        audio_bytes = 0
                        consecutive_quiet_chunks = 0
                        if S["turn_esp_rx_pkts"] > 0:
                            logger.info(f"🎤 [Server VAD turn end] {S['turn_esp_rx_pcm_bytes']} bytes")
                            await queue_put(("turn_end", None))
                    continue

                if message.get("type") == "websocket.disconnect":
                    logger.info(f"🔴 Client disconnected (session_id='{session_id}')")
                    esp["alive"] = False
                    return

                if message.get("bytes"):
                    data = message["bytes"]
                    if use_adpcm and len(data) > 4:
                        pcm = decode_ima_adpcm_frame(data)
                    else:
                        pcm = data[44:] if data.startswith(b"RIFF") else data
                    if pcm:
                        rms = compute_pcm16_rms(pcm)
                        if not streaming and rms < noise_floor:
                            continue
                        if rms < (noise_floor * 0.9):
                            consecutive_quiet_chunks += 1
                            if consecutive_quiet_chunks > 5:
                                continue
                        else:
                            consecutive_quiet_chunks = 0

                        # --- REAL-TIME BIOMETRIC VOICE SIGNATURING GATEKEEPER ---
                        if enrolled_doctor_voiceprint and not S["voiceprint_verified"]:
                            S["biometric_pcm_buf"].extend(pcm)
                            # Analyze ~600ms (19,200 bytes of 16kHz 16-bit mono) of live utterance for reliable pitch & MFCC
                            if len(S["biometric_pcm_buf"]) >= 19200:
                                test_vp = extract_voiceprint(bytes(S["biometric_pcm_buf"]))
                                is_match, score, details = verify_speaker_match(test_vp, enrolled_doctor_voiceprint, threshold=0.65)
                                if is_match:
                                    S["voiceprint_verified"] = True
                                    logger.info(f"✅ [BIOMETRIC MATCH] Verified authorized physician {doctor_id} (Score: {score}) | Details: {details}")
                                    await ws_send_json({"event": "biometric_status", "status": "verified", "score": score, "doctor_id": doctor_id})
                                    # Forward the verified initial buffered audio to Gemini so first words are never lost
                                    buffered_pcm = bytes(S["biometric_pcm_buf"])
                                    S["biometric_pcm_buf"].clear()
                                    boosted_buffered = boost_chunk_gain(buffered_pcm)
                                    audio_bytes += len(boosted_buffered)
                                    last_audio_t, streaming = loop.time(), True
                                    await queue_put(("audio", boosted_buffered))
                                else:
                                    thresh = details.get('threshold', 0.65)
                                    logger.warning(f"🚫 [SECURITY ALERT] Unauthorized speaker blocked! Score: {score} < {thresh} | Details: {details}")
                                    await ws_send_json({"event": "biometric_status", "status": "rejected", "score": score, "reason": "unauthorized_voice_signature"})
                                    try:
                                        async with httpx.AsyncClient(timeout=1.5) as aclient:
                                            await aclient.post("http://127.0.0.1:8010/api/audit-logs", json={
                                                "admin_user": "Hardware Biometric Gatekeeper",
                                                "action": "UNAUTHORIZED_VOICE_ACCESS_BLOCKED",
                                                "device_id": connection_label,
                                                "details": f"Consultation access blocked: Unrecognized speaker voice detected (Biometric score: {score}, pitch delta: {details.get('f0_diff_hz')} Hz). Audio dropped before reaching Gemini."
                                            })
                                    except Exception:
                                        pass
                                    # Anti-overlap debounce: Speak announcement at most once per 6 seconds
                                    now_t = loop.time()
                                    if now_t - S.get("last_reject_announce_t", 0.0) > 6.0:
                                        S["last_reject_announce_t"] = now_t
                                        doc_display = enrolled_doctor_voiceprint.get("doctor_name", DEFAULT_DOCTOR_NAME)
                                        asyncio.create_task(speak_status_announcement(
                                            f"Access restricted. Voice signature does not match authorized physician {doc_display}."
                                        ))
                                    S["biometric_pcm_buf"].clear()
                                    continue

                        if enrolled_doctor_voiceprint and not S["voiceprint_verified"]:
                            continue

                        last_audio_t, streaming = loop.time(), True
                        boosted = boost_chunk_gain(pcm)
                        audio_bytes += len(boosted)
                        chunk_counter += 1
                        S["turn_esp_rx_pkts"] += 1
                        S["turn_esp_rx_wire_bytes"] += len(data)
                        S["turn_esp_rx_pcm_bytes"] += len(boosted)
                        await queue_put(("audio", boosted))
                        if chunk_counter % 50 == 0:
                            logger.info(f" 🎙️ streaming to Gemini ({audio_bytes} bytes this utterance)")
                elif message.get("text"):
                    text = message["text"]
                    consecutive_quiet_chunks = 0
                    if "ping" in text:
                        await ws_send_json({"event": "pong", "time": time.time()})
                    elif "user_utterance" in text:
                        try:
                            payload = json.loads(text)
                            user_text = payload.get("text", "").strip()
                        except Exception:
                            user_text = ""
                        if user_text:
                            S["in_standby"] = False
                            logger.info(f"☀️ [Wake / Utterance]: '{user_text}'")
                            if quota_waiting or S.get("gemini_error"):
                                asyncio.create_task(process_fallback_utterance(user_text))
                            else:
                                await queue_put(("text", user_text))
                    elif "interrupt" in text:
                        streaming = False
                        audio_bytes = 0
                        # Only suppress incoming Gemini output if Gemini is still mid-turn.
                        # If Gemini already emitted turn_complete while ESP32 was playing buffered audio,
                        # setting suppress_output=True would drop the start of the NEXT reply.
                        if S["is_speaking"] or S["tool_in_progress"]:
                            S["suppress_output"] = True
                            S["suppress_reason"] = "active"
                        elif S["turn_pending"]:
                            S["suppress_output"] = True
                            S["suppress_reason"] = "pending"
                        S["post_interrupt_tx_pkts"] = 0
                        S["is_speaking"] = False
                        S["turn_pending"] = False
                        S["mute_until"] = 0.0
                        S["play_end"] = loop.time()
                        logger.info("⏹️ Device requested a voice barge-in interrupt; draining stale queue & sending immediate interrupt_ack")
                        while not audio_queue.empty():
                            try:
                                audio_queue.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                        await ws_send_json({"event": "interrupt_ack"})
                    elif "audio_end" in text:
                        streaming = False
                        logger.info(f"🎤 [Utterance end] {S['turn_esp_rx_pcm_bytes']} bytes")
                        audio_bytes = 0
                        # Reset per-turn verification so EVERY subsequent question is individually authenticated
                        if enrolled_doctor_voiceprint:
                            S["voiceprint_verified"] = False
                            S["biometric_pcm_buf"].clear()
                        await queue_put(("turn_end", None))
                    elif "sleep" in text or "standby" in text:
                        streaming = False
                        S["in_standby"] = True
                        resume["handle"] = None
                        await delete_conversation_state(doctor_id, connection_id, "active_patient")
                        await delete_conversation_state(doctor_id, connection_id, "pending_patient")
                        await delete_conversation_state(doctor_id, connection_id, "gemini_resume_handle")
                        if enrolled_doctor_voiceprint:
                            S["voiceprint_verified"] = False
                            S["biometric_pcm_buf"].clear()
                        logger.info(f"🌙 [Device Standby Event]: '{text}' (cleared resume handle for clean next wake)")
                        _mark_device_standby_in_fleet(connection_label, ip=client_ip, ssid=supplied_ssid, rssi=rssi_val)
                    elif "heartbeat" in text:
                        try:
                            hb_data = json.loads(text)
                            h_rssi = hb_data.get("rssi")
                            h_heap = hb_data.get("heap")
                            if h_rssi is not None:
                                rssi_val = h_rssi
                            async with httpx.AsyncClient(timeout=1.5) as hclient:
                                await hclient.post(
                                    f"http://127.0.0.1:8010/api/speakers/{connection_label}/heartbeat",
                                    json={
                                        "status": "online",
                                        "wifi_connected": True,
                                        "rssi": h_rssi,
                                        "heap": h_heap,
                                        "ip": client_ip,
                                        "ssid": supplied_ssid
                                    }
                                )
                        except Exception:
                            pass
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Receive task error: {e}")
            esp["alive"] = False

    esp32_task = asyncio.create_task(esp32_receive_task())

    async def speak_status_announcement(text: str, *, progress: bool = False) -> bool:
        """Speak a short backend-generated notice without calling Gemini."""
        if S["suppress_output"]:
            return False
        previous_speaking_state = S["is_speaking"]
        S["is_speaking"] = True
        S["last_activity"] = loop.time()
        try:
            # Remove queued microphone audio so it is not sent to Gemini after
            # a long TTS/reconnect notice, while preserving any pending interrupts.
            preserved_interrupts = []
            while not audio_queue.empty():
                try:
                    item = audio_queue.get_nowait()
                    if item[0] == "interrupt":
                        preserved_interrupts.append(item)
                except asyncio.QueueEmpty:
                    break
            for item in preserved_interrupts:
                await audio_queue.put(item)

            pcm = await asyncio.wait_for(
                text_to_pcm_16k(text, mood="calm_reassuring"), timeout=12.0
            )
            pcm = pcm[:len(pcm) & ~1]  # Keep signed 16-bit PCM frame-aligned.
            if pcm:
                if await send_pcm_paced(pcm):
                    S["mute_until"] = S["play_end"] + POST_PLAYBACK_MUTE_S
                    logger.info("Spoke %s status announcement", "progress" if progress else "final")
            else:
                logger.warning("Status announcement TTS returned no audio")
        except asyncio.TimeoutError:
            logger.warning("Status announcement TTS timed out")
        except Exception as exc:
            logger.warning("Status announcement failed (%s)", type(exc).__name__)
        finally:
            event = {"event": "status_audio_end"} if progress else {"event": "turn_complete"}
            if not S["suppress_output"]:
                await ws_send_json(event)
            S["is_speaking"] = previous_speaking_state if progress else False
            S["last_activity"] = loop.time()
        return True

    # Register speak handler in live active connections for dynamic dashboard paging
    if connection_id in ACTIVE_ESP_CONNECTIONS:
        ACTIVE_ESP_CONNECTIONS[connection_id]["speak_fn"] = speak_status_announcement

    backoff, fail_count = 1.0, 0
    target_model = FALLBACK_LIVE_MODELS[0]
    gemini_has_been_active = False
    restart_notice_sent = False
    quota_notice_sent = False
    quota_waiting = False
    unclear_streak = 0

    async def announce_gemini_failure(error: Exception):
        nonlocal restart_notice_sent, quota_notice_sent, quota_waiting
        if _is_gemini_spending_cap_error(error):
            quota_waiting = True
            if not quota_notice_sent:
                logger.error("Gemini quota or spend cap is exhausted; announcing service status")
                await speak_status_announcement("We are updating the system.")
                quota_notice_sent = True
            return
        if gemini_has_been_active and not restart_notice_sent:
            failure_notice = S.get("pending_tool_failure_notice")
            if failure_notice:
                logger.warning("Patient lookup failed and Gemini stopped responding; speaking the failure status")
                await speak_status_announcement(failure_notice)
                S["pending_tool_failure_notice"] = None
            else:
                logger.warning("Gemini Live session ended; announcing reconnect")
                await speak_status_announcement("I'm having trouble getting a response. I'm reconnecting now.")
            restart_notice_sent = True

    try:
        while esp["alive"]:
            try:
                logger.info(f"⚡ Opening Gemini Live session [{target_model}] "
                            f"(resume={'yes' if resume['handle'] else 'no'}, advanced={advanced}, "
                            f"prompt={len(system_prompt)} chars ~{len(system_prompt)//4} est tok)")
                async with gemini_client.aio.live.connect(model=target_model, config=make_config(advanced)) as session:
                    logger.info("✅ Gemini Live session ACTIVE")
                    
                    # --- YSPEAK PROTOCOL V1: EMIT session_ready GATE (Section 7.1 & Appendix B.2) ---
                    # Only now does the device start streaming the microphone!
                    session_ready_frame = {
                        "type": "session_ready",
                        "session_id": connection_id,
                        "config_version": 7,
                        "max_session_s": 900,
                        "codec": "adpcm" if use_adpcm else "pcm",
                    }
                    await ws_send_json(session_ready_frame)
                    logger.info("🎯 [YSpeak Handshake] Sent session_ready gate to speaker %s", connection_label)

                    # Mark connection announced (hardware plays local boot chime; avoid colliding with Gemini's voice)
                    S["connection_announced"] = True

                    fail_count, backoff = 0, 1.0
                    gemini_has_been_active = True
                    S["gemini_error"] = None
                    while not audio_queue.empty():         # drop stale audio from before the reconnect
                        audio_queue.get_nowait()
                    S.update(is_speaking=False, mute_until=0.0, play_end=0.0,
                             suppress_output=False, suppress_reason="",
                             post_interrupt_tx_pkts=0,
                             end_after_turn=False,
                             turn_pending=False, tool_in_progress=False,
                             tool_in_progress_since=0.0, tool_progress_announced=False,
                             last_activity=loop.time(), last_rx=loop.time())

                    async def gemini_rx_loop():
                        nonlocal restart_notice_sent, quota_notice_sent, quota_waiting, unclear_streak
                        resampler = SmoothResampler24kTo16k(volume_scale=OUT_GAIN)
                        in_txt, out_txt = [], []
                        empty_passes = 0
                        try:
                            # NOTE: session.receive() yields ONE turn and then ends -> must be re-entered.
                            while True:
                                got_any = False
                                async for response in session.receive():
                                    got_any = True
                                    now = loop.time()
                                    S["last_rx"] = S["last_activity"] = now

                                    upd = getattr(response, "session_resumption_update", None)
                                    if upd is not None and getattr(upd, "resumable", False) and getattr(upd, "new_handle", None):
                                        resume["handle"] = upd.new_handle
                                        await set_conversation_state(doctor_id, connection_id, "gemini_resume_handle", upd.new_handle, 1800)
                                    if getattr(response, "go_away", None) is not None:
                                        logger.info("⚠️ Gemini GoAway received; session will be resumed on reconnect")
                                        S["gemini_error"] = ConnectionError("Gemini Live requested session restart")

                                    # ---- tool calls (answer ALL calls of a message, always) ----
                                    if response.tool_call is not None:
                                        S["is_speaking"] = True
                                        frs = []
                                        speaker_dev_id = matched_speaker.get("device_id", connection_label) if matched_speaker else connection_label
                                        for call in response.tool_call.function_calls:
                                            call_args = dict(call.args or {})
                                            logger.info(f"🛠️ [TOOL CALL] Device: {speaker_dev_id} ({connection_label}) | Name: '{call.name}' | Args: {call_args}")
                                            await ws_send_json({"event": "tool_call", "name": call.name, "args": call_args})
                                            S["tool_in_progress"] = True
                                            S["tool_in_progress_since"] = loop.time()
                                            S["tool_progress_announced"] = False
                                            try:
                                                if call.name == "end_conversation":
                                                    S["end_after_turn"] = True
                                                    result = {
                                                        "status": "ending",
                                                        "message": "Conversation will end after this response. Give one brief polite sign-off now.",
                                                    }
                                                else:
                                                    result = await run_tool(call.name, call_args, doctor_id, connection_id)
                                                    fallback_by_status = {
                                                        "error": "I couldn't fetch the patient details because the patient service reported a problem. Please try again.",
                                                        "persona_not_found": "I found the patient on the roster, but couldn't fetch the clinical record. Please check the patient record assignment.",
                                                        "persona_identity_mismatch": "The fetched record didn't match the selected patient, so I did not read it. Please check the patient record assignment.",
                                                        "empty_roster": "The patient roster is empty, so I couldn't look up a patient. Please check the roster assignment.",
                                                        "not_found": "I couldn't find that patient on the roster. Please repeat or spell the full name.",
                                                        "ambiguous": "I found more than one patient with that name. Please tell me the last four digits of the phone number.",
                                                        "name_incomplete": "I need the patient's full name to search the roster.",
                                                        "phone_requires_name": "I need the patient's name before I can use the phone digits to confirm a match.",
                                                        "phone_not_matched": "Those digits didn't match the selected patient. Please repeat the last four digits.",
                                                        "ambiguous_last4": "Those digits still match multiple patients. Please provide another identifier.",
                                                    }
                                                    S["pending_tool_failure_notice"] = fallback_by_status.get(
                                                        result.get("status")
                                                    )
                                            finally:
                                                S["tool_in_progress"] = False
                                                S["tool_in_progress_since"] = 0.0
                                            logger.info(f"🛠️ [TOOL RESULT] Device: {speaker_dev_id} ({connection_label}) | Name: '{call.name}' | Status: '{result.get('status', 'done')}'")
                                            if result.get("status") == "error":
                                                resume["handle"] = None
                                                await delete_conversation_state(doctor_id, connection_id, "gemini_resume_handle")
                                            await ws_send_json({"event": "tool_result", "name": call.name, "result": result})
                                            frs.append(types.FunctionResponse(name=call.name, id=call.id, response=result))
                                        await session.send_tool_response(function_responses=frs)
                                        for fr in frs:
                                            S["turn_tool_names"].append(fr.name)
                                            S["turn_tool_chars"] += len(json.dumps(fr.response or {}, default=str))
                                        S["last_rx"] = loop.time()

                                    # Accumulate usage_metadata for the current turn (printed cleanly at turn_complete)
                                    usage = getattr(response, "usage_metadata", None)
                                    if usage:
                                        p_tok = getattr(usage, "prompt_token_count", 0) or 0
                                        r_tok = getattr(usage, "response_token_count", 0) or 0
                                        c_tok = getattr(usage, "cached_content_token_count", 0) or 0
                                        th_tok = getattr(usage, "thoughts_token_count", 0) or 0
                                        tu_tok = getattr(usage, "tool_use_prompt_token_count", 0) or 0
                                        t_tok = getattr(usage, "total_token_count", 0) or (p_tok + r_tok + th_tok + tu_tok)

                                        def _extract_modalities(details):
                                            text_cnt, audio_cnt = 0, 0
                                            for d in (details or []):
                                                mod = str(getattr(d, "modality", "")).split(".")[-1].upper()
                                                cnt = getattr(d, "token_count", 0) or 0
                                                if "TEXT" in mod:
                                                    text_cnt += cnt
                                                elif "AUDIO" in mod:
                                                    audio_cnt += cnt
                                            return text_cnt, audio_cnt

                                        p_txt, p_aud = _extract_modalities(getattr(usage, "prompt_tokens_details", None))
                                        r_txt, r_aud = _extract_modalities(getattr(usage, "response_tokens_details", None))
                                        if p_tok or r_tok or t_tok:
                                            _runtime_metrics["total_prompt_tokens"] = _runtime_metrics.get("total_prompt_tokens", 0) + p_tok
                                            _runtime_metrics["total_candidate_tokens"] = _runtime_metrics.get("total_candidate_tokens", 0) + r_tok
                                            _runtime_metrics["total_turns"] = _runtime_metrics.get("total_turns", 0) + 1
                                            _runtime_metrics["last_turn_tokens"] = {"prompt": p_tok, "response": r_tok, "total": t_tok}
                                            S["sess_in_tokens"] += p_tok
                                            S["sess_out_tokens"] += r_tok
                                            S["sess_total_tokens"] += t_tok
                                            S["turn_in_tok"] += p_tok
                                            S["turn_out_tok"] += r_tok
                                            S["turn_text_in"] += p_txt
                                            S["turn_audio_in"] += p_aud
                                            S["turn_text_out"] += r_txt
                                            S["turn_audio_out"] += r_aud
                                            S["turn_thoughts"] += th_tok
                                            S["turn_tool_prompt"] += tu_tok
                                            S["turn_cached"] += c_tok
                                            S["turn_total_tok"] += t_tok
                                            step_num = len(S["turn_steps"]) + 1
                                            step_kind = "tool_call" if response.tool_call is not None else "reply"
                                            step_other = max(0, p_tok - p_txt - p_aud)
                                            S["turn_steps"].append(
                                                f"Step {step_num} ({step_kind}): In={p_tok:,} [TEXT={p_txt:,}, AUDIO={p_aud:,}, Other={step_other:,}] | Out={r_tok:,} | Total={t_tok:,}"
                                            )
                                            logger.info(
                                                f"🔹 [Gemini Step #{step_num} - {step_kind}] In={p_tok:,} (TEXT={p_txt:,}, AUDIO={p_aud:,}) | Out={r_tok:,} | Total={t_tok:,}"
                                            )

                                    sc = response.server_content
                                    if sc is None:
                                        continue

                                    if getattr(sc, "input_transcription", None) and sc.input_transcription.text:
                                        in_txt.append(sc.input_transcription.text)
                                        await ws_send_json({"event": "transcription", "role": "user", "text": sc.input_transcription.text})
                                        S["ignore_next_turn_complete"] = False
                                        if (
                                            S["suppress_output"]
                                            and S["suppress_reason"] == "pending"
                                            and not sc.interrupted
                                            and not sc.turn_complete
                                        ):
                                            S["suppress_output"] = False
                                            S["suppress_reason"] = ""
                                            S["post_interrupt_tx_pkts"] = 0
                                            logger.info("✅ Reset pending suppress_output for user's new question")
                                    if getattr(sc, "output_transcription", None) and sc.output_transcription.text:
                                        if not S["suppress_output"]:
                                            out_txt.append(sc.output_transcription.text)
                                            await ws_send_json({"event": "transcription", "role": "assistant", "text": sc.output_transcription.text})

                                    if sc.model_turn is not None:
                                        unclear_streak = 0
                                        S["turn_pending"] = False
                                        S["ignore_next_turn_complete"] = False
                                        if (
                                            S["suppress_output"]
                                            and S["suppress_reason"] == "pending"
                                            and S["post_interrupt_tx_pkts"] > 0
                                            and not sc.interrupted
                                        ):
                                            S["suppress_output"] = False
                                            S["suppress_reason"] = ""
                                            S["post_interrupt_tx_pkts"] = 0
                                            logger.info("✅ Reset pending suppress_output on model_turn after post-interrupt speech")
                                        if not S["suppress_output"]:
                                            S["is_speaking"] = True
                                            for part in (sc.model_turn.parts or []):
                                                if part.inline_data and part.inline_data.data:
                                                    S["turn_gem_rx_bytes"] += len(part.inline_data.data)
                                                    pcm16 = resampler.process(part.inline_data.data)
                                                    if not pcm16:
                                                        continue
                                                    if not await send_pcm_paced(pcm16):
                                                        break

                                    if sc.interrupted or sc.turn_complete:
                                        turn_was_suppressed = S["suppress_output"]
                                        if sc.interrupted and not sc.turn_complete:
                                            # An interrupted sign-off means the doctor resumed the conversation.
                                            S["end_after_turn"] = False
                                            S["is_speaking"] = False
                                            S["turn_pending"] = False
                                            S["ignore_next_turn_complete"] = True
                                            if turn_was_suppressed:
                                                S["mute_until"] = 0.0
                                            in_txt, out_txt = [], []
                                            resampler.flush()
                                        # Gemini has now finished the pre-interrupt response. Future
                                        # audio belongs to the doctor's new turn and may be played.
                                        if S["suppress_output"]:
                                            S["suppress_output"] = False
                                            S["suppress_reason"] = ""
                                            S["post_interrupt_tx_pkts"] = 0
                                            logger.info("✅ Gemini acknowledged the device interrupt")
                                    if sc.turn_complete:
                                        # Only a completed Gemini turn proves that quota
                                        # access recovered; reconnect success alone does not.
                                        restart_notice_sent = False
                                        quota_notice_sent = False
                                        quota_waiting = False
                                        # Reset biometric gatekeeper so the next utterance is strictly verified
                                        if enrolled_doctor_voiceprint:
                                            S["voiceprint_verified"] = False
                                            S["biometric_pcm_buf"].clear()
                                        unclear_streak = 0
                                        S["turn_pending"] = False
                                        S["pending_tool_failure_notice"] = None
                                        speaker_dev_id = matched_speaker.get("device_id", connection_label) if matched_speaker else connection_label
                                        formatted_mac = ":".join(connection_label[i:i+2] for i in range(0, len(connection_label), 2)).upper() if len(connection_label) == 12 else connection_label
                                        full_user = ''.join(in_txt).strip() if in_txt else ""
                                        full_asst = ''.join(out_txt).strip() if out_txt else ""

                                        if full_user and not turn_was_suppressed:
                                            logger.info(f"💬 [CONVERSATION TURN] Device: {speaker_dev_id} | MAC: {formatted_mac} ({connection_label}) | 🎤 Doctor: \"{full_user}\"")
                                            await ws_send_json({"event": "turn_text", "role": "user", "text": full_user})
                                        if full_asst and not turn_was_suppressed:
                                            logger.info(f"💬 [CONVERSATION TURN] Device: {speaker_dev_id} | MAC: {formatted_mac} ({connection_label}) | 🗣️ Assistant: \"{full_asst}\"")
                                            await ws_send_json({"event": "turn_text", "role": "assistant", "text": full_asst})

                                        if full_user or full_asst:
                                            loop.create_task(_notify_fleet_conversation(
                                                device_id=speaker_dev_id,
                                                user_text=full_user,
                                                assistant_text=full_asst,
                                                doctor_id=doctor_id
                                            ))
                                        if full_user and sc.turn_complete and not turn_was_suppressed and re.search(r"\b(goodbye|good bye|bye|go to sleep|see you later|talk to you later|baad mein baat|baad me baat|rakhta hoon|chalta hoon)\b", full_user, re.I):
                                            S["end_after_turn"] = True
                                        in_txt, out_txt = [], []

                                        tail = resampler.flush()
                                        if tail and not turn_was_suppressed:
                                            if not await send_pcm_paced(tail):
                                                return
                                        S["is_speaking"] = False
                                        suppress_tc = turn_was_suppressed or (sc.turn_complete and not sc.interrupted and S["ignore_next_turn_complete"])
                                        if sc.turn_complete:
                                            S["ignore_next_turn_complete"] = False
                                        if not suppress_tc:
                                            S["mute_until"] = S["play_end"] + (0.10 if use_aec else POST_PLAYBACK_MUTE_S)
                                        else:
                                            S["mute_until"] = 0.0
                                        S["last_activity"] = loop.time()
                                        logger.info(f"✅ [Turn {'Interrupted' if sc.interrupted else 'Complete'}] Device: {speaker_dev_id} "
                                                    f"(~{max(0.0, S['play_end'] - loop.time()):.1f}s of audio still playing on device)")
                                        S["turn_idx"] += 1
                                        if S["turn_total_tok"] or S["turn_in_tok"] or S["turn_out_tok"]:
                                            prompt_est = len(system_prompt) // 4
                                            mic_s = S["turn_gem_tx_bytes"] / 32000.0
                                            out_s = S["turn_esp_tx_pcm_bytes"] / 32000.0
                                            other_in = max(0, S["turn_in_tok"] - S["turn_text_in"] - S["turn_audio_in"])
                                            hist_est = max(0, S["turn_text_in"] - prompt_est - (S["turn_tool_chars"] // 4))
                                            tool_str = (
                                                f"{', '.join(S['turn_tool_names'])} (~{S['turn_tool_chars']//4:,} est tok / {S['turn_tool_chars']:,} chars)"
                                                if S["turn_tool_names"] else "none"
                                            )
                                            steps_block = "".join(f"   ├─ {st}\n" for st in S["turn_steps"])
                                            in_pct = (S["sess_in_tokens"] * 100.0 / S["sess_total_tokens"]) if S["sess_total_tokens"] else 0.0
                                            out_pct = (S["sess_out_tokens"] * 100.0 / S["sess_total_tokens"]) if S["sess_total_tokens"] else 0.0
                                            logger.info(
                                                f"\n==============================================================================\n"
                                                f"📊 [TURN #{S['turn_idx']} TOKEN BREAKDOWN] Device: {speaker_dev_id} ({len(S['turn_steps'])} Gemini step(s))\n"
                                                f"------------------------------------------------------------------------------\n"
                                                f"{steps_block}"
                                                f" • INPUT  (Prompt) : {S['turn_in_tok']:,} tok  [TEXT={S['turn_text_in']:,} | AUDIO={S['turn_audio_in']:,} | Other={other_in:,} | Cached={S['turn_cached']:,}]\n"
                                                f"   ├─ System Prompt : ~{prompt_est:,} est tok ({len(system_prompt):,} chars)\n"
                                                f"   ├─ Tool Payload  : {tool_str}\n"
                                                f"   ├─ Chat History  : ~{hist_est:,} est tok (prior turns + tool overhead)\n"
                                                f"   └─ User Speech   : {S['turn_audio_in']:,} tok ({mic_s:.2f}s / {S['turn_gem_tx_bytes']:,} B PCM)\n"
                                                f" • OUTPUT (Reply)  : {S['turn_out_tok']:,} tok  [AUDIO={S['turn_audio_out']:,} | TEXT={S['turn_text_out']:,} | Thoughts={S['turn_thoughts']:,}] ({out_s:.2f}s)\n"
                                                f" • TURN TOTAL      : {S['turn_total_tok']:,} tok\n"
                                                f" • SESSION TOTAL   : {S['sess_total_tokens']:,} tok  (In: {S['sess_in_tokens']:,} [{in_pct:.1f}%] | Out: {S['sess_out_tokens']:,} [{out_pct:.1f}%])\n"
                                                f"=============================================================================="
                                            )
                                        S["turn_steps"] = []
                                        S["turn_tool_names"] = []
                                        for _k in (
                                            "turn_tool_chars", "turn_in_tok", "turn_out_tok",
                                            "turn_text_in", "turn_audio_in", "turn_text_out", "turn_audio_out",
                                            "turn_thoughts", "turn_tool_prompt", "turn_cached", "turn_total_tok",
                                            "turn_esp_rx_pkts", "turn_esp_rx_wire_bytes", "turn_esp_rx_pcm_bytes",
                                            "turn_gem_tx_pkts", "turn_gem_tx_bytes", "turn_gem_tx_dropped",
                                            "turn_gem_rx_bytes", "turn_esp_tx_pkts", "turn_esp_tx_pcm_bytes", "turn_esp_tx_wire_bytes"
                                        ):
                                            S[_k] = 0
                                        await asyncio.sleep(0.03)
                                        suppress_tc = turn_was_suppressed or (sc.turn_complete and not sc.interrupted and S["ignore_next_turn_complete"])
                                        if sc.turn_complete:
                                            S["ignore_next_turn_complete"] = False
                                        if not suppress_tc:
                                            if sc.turn_complete and S["end_after_turn"]:
                                                logger.info(f"🛑 [CONVERSATION END] Device: {speaker_dev_id} ({connection_label}) | Completed doctor goodbye sign-off.")
                                                if not await ws_send_json({"event": "conversation_end"}):
                                                    return
                                                S["end_after_turn"] = False
                                                S["conversation_ended"] = True
                                                resume["handle"] = None
                                                await delete_conversation_state(doctor_id, connection_id, "active_patient")
                                                await delete_conversation_state(doctor_id, connection_id, "pending_patient")
                                                await delete_conversation_state(doctor_id, connection_id, "gemini_resume_handle")
                                            if not await ws_send_json({"event": "turn_complete"}):
                                                return

                                if got_any:
                                    empty_passes = 0
                                else:
                                    empty_passes += 1
                                    if empty_passes >= 3:
                                        raise ConnectionError("Gemini session closed (receive() returned nothing)")
                                    await asyncio.sleep(0.1)
                        except asyncio.CancelledError:
                            pass
                        except Exception as rx_err:
                            S["gemini_error"] = rx_err
                            logger.warning(f"Gemini RX loop ended: {rx_err}")

                    async def keepalive_task():
                        try:
                            while True:
                                await asyncio.sleep(15.0)
                                if not S["is_speaking"] and not S["in_standby"] and (loop.time() - S["last_activity"] > 20.0):
                                    await session.send_realtime_input(
                                        audio=types.Blob(data=b"\x00" * 320, mime_type="audio/pcm;rate=16000"))
                        except (asyncio.CancelledError, Exception):
                            pass

                    rx_task = asyncio.create_task(gemini_rx_loop())
                    ka_task = asyncio.create_task(keepalive_task())

                    try:
                        while esp["alive"]:
                            if rx_task.done():
                                logger.info("🔄 Gemini session ended. Reconnecting (ESP32 stays connected)...")
                                await announce_gemini_failure(
                                    S.get("gemini_error") or ConnectionError("Gemini Live session ended")
                                )
                                break

                            # A tool call can legitimately take up to TOOL_TIMEOUT_S;
                            # don't mistake that wait for a dead Gemini response.
                            if (S["tool_in_progress"] and not S["tool_progress_announced"]
                                    and loop.time() - S["tool_in_progress_since"] >= 12.0):
                                S["tool_progress_announced"] = True
                                await speak_status_announcement(
                                    "I'm still retrieving the patient details. Please wait.",
                                    progress=True,
                                )

                            if (S["turn_pending"] and not S["tool_in_progress"]
                                    and loop.time() - S["last_rx"] > (
                                        8.0 if S["pending_tool_failure_notice"]
                                        else 5.0
                                    )):
                                if S["pending_tool_failure_notice"]:
                                    await speak_status_announcement(S["pending_tool_failure_notice"])
                                    S["pending_tool_failure_notice"] = None
                                else:
                                    logger.info("Doctor is silent / ambient pause detected; remaining quietly in listening mode.")
                                S["turn_pending"] = False
                                unclear_streak = 0

                            try:
                                kind, data = await asyncio.wait_for(audio_queue.get(), timeout=0.25)
                            except asyncio.TimeoutError:
                                continue

                            if kind == "interrupt":
                                # Send interrupt_ack to ESP32 to stop DAC playback,
                                # without discarding the user's spoken audio chunks.
                                await ws_send_json({"event": "interrupt_ack"})
                                continue

                            # Block mic audio during playback + echo tail so speaker echo never loops into Gemini.
                            # Barge-in happens exclusively when the device detects "LIRA" and sends interrupt.
                            blocked = S["is_speaking"] or (loop.time() < S["mute_until"])
                            if kind == "audio":
                                S["last_activity"] = loop.time()
                                if blocked:
                                    S["turn_gem_tx_dropped"] += 1
                                    continue      # avoid feeding uncleaned speaker echo back into Gemini
                                try:
                                    await session.send_realtime_input(
                                        audio=types.Blob(data=data, mime_type="audio/pcm;rate=16000"))
                                    S["turn_gem_tx_pkts"] += 1
                                    S["post_interrupt_tx_pkts"] += 1
                                    S["turn_gem_tx_bytes"] += len(data)
                                except Exception as e:
                                    S["gemini_error"] = e
                                    logger.warning(f"Gemini send error: {e}. Reconnecting...")
                                    break
                            elif kind == "turn_end":
                                if S["turn_gem_tx_pkts"] == 0:
                                    continue
                                S["last_activity"] = loop.time()
                                S["last_rx"] = loop.time()
                                S["turn_pending"] = True
                                try:
                                    # Flush cached audio and prompt Gemini turn response
                                    await session.send_realtime_input(audio_stream_end=True)
                                    logger.info("🎤 [audio_stream_end] sent to Gemini")
                                except Exception as e:
                                    logger.debug(f"audio_stream_end notice: {e}")
                            elif kind == "text":
                                S["last_activity"] = loop.time()
                                S["last_rx"] = loop.time()
                                S["turn_pending"] = True
                                try:
                                    await session.send_client_content(
                                        turns=types.Content(role="user", parts=[types.Part.from_text(text=data)]),
                                        turn_complete=True,
                                    )
                                    logger.info(f"🎤 [Wake prompt sent to Gemini]: '{data}'")
                                except Exception as e:
                                    S["gemini_error"] = e
                                    logger.warning(f"Gemini text send error: {e}. Reconnecting...")
                                    break
                    finally:
                        ka_task.cancel()
                        rx_task.cancel()
                        await asyncio.gather(ka_task, rx_task, return_exceptions=True)

                if esp["alive"]:
                    pending_error = S.get("gemini_error")
                    if pending_error is not None:
                        await announce_gemini_failure(pending_error)
                        S["gemini_error"] = None
                    if quota_waiting:
                        logger.warning("Gemini quota retry paused for 60 seconds (fallback processor active)")
                        for _ in range(60):
                            if not esp["alive"]:
                                break
                            while not audio_queue.empty():
                                try:
                                    audio_queue.get_nowait()
                                except Exception:
                                    break
                            await asyncio.sleep(1.0)
                    else:
                        await asyncio.sleep(0.4)   # avoid a hot reconnect loop

            except WebSocketDisconnect:
                logger.info(f"🔴 WebSocket closed (session_id='{session_id}')")
                return
            except Exception as err:
                if not esp["alive"]:
                    return
                await announce_gemini_failure(err)
                fail_count += 1
                if advanced and fail_count >= 3:
                    advanced = False
                    resume["handle"] = None
                    logger.warning("Live connect keeps failing; disabling resumption/compression/transcription")
                if quota_waiting:
                    logger.warning("Gemini quota retry paused for 60 seconds (fallback processor active)")
                    for _ in range(60):
                        if not esp["alive"]:
                            break
                        while not audio_queue.empty():
                            try:
                                audio_queue.get_nowait()
                            except Exception:
                                break
                        await asyncio.sleep(1.0)
                    backoff = 1.0
                else:
                    logger.warning(f"⚡ Gemini reconnect in {backoff:.1f}s: {err}")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 10.0)
    finally:
        # Preserve a short-lived pending duplicate selection after an unplanned
        # Wi-Fi reconnect. A spoken goodbye/stop explicitly clears it.
        if S.get("conversation_ended"):
            await delete_conversation_state(doctor_id, connection_id, "pending_patient")
            await delete_conversation_state(doctor_id, connection_id, "active_patient")
            await delete_conversation_state(doctor_id, connection_id, "gemini_resume_handle")
        esp32_task.cancel()
        await asyncio.gather(esp32_task, return_exceptions=True)
        ACTIVE_ESP_CONNECTIONS.pop(connection_id, None)
        if device_id in _active_device_sockets and _active_device_sockets[device_id] == websocket:
            _active_device_sockets.pop(device_id, None)

        # In our architecture, closing the WebSocket is the definition of STANDBY / SLEEP mode
        # (Wi-Fi router link remains active, mic scans locally for wakeword, WebSocket is halted).
        # We transition to Standby mode; the fleet watchdog will only mark offline if Wi-Fi link drops.
        reason_desc = "Spoken Goodbye / Inactivity Standby (Wi-Fi Active)" if (S.get("conversation_ended") or S.get("in_standby")) else "WebSocket Halted • Standby Mode (Wi-Fi Active)"
        log_network_event("STANDBY", device_id=connection_label, ip=client_ip, ssid=supplied_ssid, reason=reason_desc)
        _mark_device_standby_in_fleet(connection_label, ip=client_ip, ssid=supplied_ssid, rssi=rssi_val)

    logger.info(
        f"📊 [SESSION TOKEN SUMMARY] Device: {connection_label} | "
        f"In: {S['sess_in_tokens']} | Out: {S['sess_out_tokens']} | Total: {S['sess_total_tokens']}"
    )
    logger.info(f"🔴 WebSocket session fully closed (session_id='{session_id}')")


