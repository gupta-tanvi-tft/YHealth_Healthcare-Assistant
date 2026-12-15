"""
Layer: AI Tool Execution (depends ONLY on ``app.config``, ``app.patient_api``, ``app.prompts``).
Owns: ``run_tool`` dispatcher and in-memory ``_clinical_notes`` / ``_escalated_alerts`` stores.
Called by: ``app.ws_gateway``, ``app.routes`` (via shared notes store), and ``server.py``.
"""

import asyncio
import uuid
from datetime import datetime

from app.config import (
    DEFAULT_DOCTOR_NAME,
    TOOL_TIMEOUT_S,
    get_current_ist_datetime,
    get_today_date_str,
    logger,
)
from app.patient_api import (
    async_fetch_doctor_persona,
    resolve_patient,
    resolve_patient_by_phone_last4,
)
from app.prompts import part_of_day

_clinical_notes = {}
_escalated_alerts = {}


async def run_tool(fn: str, args: dict, doctor_id: str = None, connection_id: str = "") -> dict:
    try:
        if fn in ("load_patient_record", "get_patient_persona"):
            pn = args.get("patient_name", "")
            logger.info(f"🔍 Tool '{fn}': '{pn}'")
            return await asyncio.wait_for(resolve_patient(pn, doctor_id, connection_id), timeout=TOOL_TIMEOUT_S)
        if fn == "confirm_patient_by_phone_last4":
            return await asyncio.wait_for(
                resolve_patient_by_phone_last4(args.get("last_four", ""), doctor_id, connection_id),
                timeout=TOOL_TIMEOUT_S,
            )
        if fn == "add_clinical_note":
            pn = args.get("patient_name", "").strip()
            nc = args.get("note_content", "").strip()
            category = args.get("category", "Consultation Note")
            logger.info(f"📝 add_clinical_note: '{pn}' -> '{nc}' (category={category})")
            note_obj = {
                "id": str(uuid.uuid4())[:8],
                "note": nc,
                "author": f"Doctor ({doctor_id})" if doctor_id else "Doctor",
                "category": category,
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "voice_speaker_relay",
            }
            _clinical_notes.setdefault(pn, []).append(note_obj)
            return {"status": "success", "message": f"Clinical note successfully saved for {pn}."}
        if fn == "escalate_alert":
            pn, at = args.get("patient_name", ""), args.get("alert_type", "")
            logger.info(f"🚨 escalate_alert: '{pn}' -> '{at}'")
            _escalated_alerts.setdefault(pn, []).append(at)
            return {"status": "success", "message": f"Alert sent to {pn}."}
        if fn in ("get_doctor_consultations", "get_today_consultations"):
            target_date = (args.get("date") or "").strip() or get_today_date_str()
            logger.info(f"📅 Tool '{fn}': doctor={doctor_id}, date={target_date}")
            persona = await async_fetch_doctor_persona(doctor_id, target_date)
            consultations = persona.get("today_consultations") or persona.get("consultations") or []
            doc_name = (
                persona.get("doctor_details", {}).get("first_name", "") + " " +
                persona.get("doctor_details", {}).get("last_name", "")
            ).strip() or DEFAULT_DOCTOR_NAME
            return {
                "status": "success",
                "date": target_date,
                "doctor_name": doc_name,
                "consultation_count": len(consultations),
                "consultations": consultations,
                "message": (
                    f"{doc_name} has {len(consultations)} consultations scheduled for {target_date}."
                    if consultations
                    else f"{doc_name} has no consultations scheduled for {target_date}."
                ),
            }
        if fn in ("get_current_time", "get_time", "get_live_time"):
            dt = get_current_ist_datetime()
            tod = part_of_day()
            time_str = dt.strftime("%I:%M %p").lstrip("0")
            date_str = dt.strftime("%Y-%m-%d")
            day_str = dt.strftime("%A")
            logger.info(f"⏰ Tool '{fn}' -> {time_str} IST ({tod}), {day_str}, {date_str}")
            return {
                "status": "success",
                "time_ist": f"{time_str} IST",
                "date": date_str,
                "day_of_week": day_str,
                "part_of_day": tod,
                "message": f"The current time is {time_str} IST on {day_str}, {date_str}.",
            }
        return {"status": "error", "message": f"Unknown tool '{fn}'."}
    except asyncio.TimeoutError:
        logger.warning(f"Tool '{fn}' timed out")
        return {"status": "error", "message": "The patient service timed out. Ask the doctor to try again."}
    except Exception as e:
        logger.error(f"Tool '{fn}' failed: {e}", exc_info=True)
        return {"status": "error", "message": "The tool failed unexpectedly."}
