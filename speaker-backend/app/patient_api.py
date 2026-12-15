"""
Layer: Clinical Domain & Upstream APIs (depends ONLY on ``app.config`` and ``app.redis_store``).
Owns: API 1 patient roster fetch/cache, API 2 persona-hardware fetch/retry/identity
      validation, doctor persona daily cache, persona cleaning/slicing, and
      multi-tier fuzzy patient resolution.
Called by: ``app.tools``, ``app.routes``, ``app.ws_gateway``, and ``server.py``.
"""

import asyncio
import difflib
import json
import re
import time
import unicodedata

import httpx

from persona import build_persona_context

from app.config import (
    API1_REQUEST_TIMEOUT_S,
    API2_MAX_ATTEMPTS,
    API2_REQUEST_TIMEOUT_S,
    CACHE_TTL_PERSONA_S,
    CACHE_TTL_ROSTER_S,
    DOCTOR_PERSONA_API_BASE_URL,
    MAX_TOOL_RECORD_CHARS,
    PATIENTS_API_BASE_URL,
    PATIENTS_API_DOCTOR_ID,
    PERSONA_API_BASE_URL,
    PERSONA_HARDWARE_TOKEN,
    PERSONA_ID_FALLBACK_TO_ROSTER_ID,
    REDIS_DOCTOR_PERSONA_TTL_S,
    REDIS_PENDING_TTL_S,
    REDIS_PERSONA_MAP_TTL_S,
    REDIS_ROSTER_TTL_S,
    REDIS_SESSION_TTL_S,
    _URL_RE,
    get_today_date_str,
    logger,
)
from app.redis_store import (
    _metric_inc,
    _redis_key,
    _runtime_metrics,
    delete_conversation_state,
    get_conversation_state,
    get_http_client,
    redis_delete,
    redis_get_json,
    redis_get_json_with_ttl,
    redis_set_json,
    set_conversation_state,
)

# ==========================================================
# IN-MEMORY ROSTER / PERSONA CACHES & FETCH LOCKS
# ==========================================================
_roster_by_doctor = {}            # doctor_id -> (timestamp, roster_list)
_roster_status_by_doctor = {}     # doctor_id -> ready | empty | unavailable
_roster_expires_at_by_doctor = {} # doctor_id -> absolute epoch; stale fallback never extends Redis TTL
_roster_fetch_locks = {}          # doctor_id -> serialize refreshes and share one in-flight API 1 fetch
_roster_fetch_generation = {}     # doctor_id -> incremented after each completed API 1 request
_persona_by_id = {}               # patient_id -> (timestamp, persona_dict)
_persona_status_by_id = {}        # doctor_id:patient_id -> last API 2 HTTP status or error
_persona_fetch_locks = {}         # doctor_id:patient_id -> share one in-flight API 2 request
_doctor_persona_by_day = {}       # doctor_id:date -> (timestamp, persona_dict)
_doctor_persona_locks = {}        # doctor_id:date -> share one in-flight doctor persona request

# ==========================================================
# PERSONA HELPERS
# ==========================================================
_DROP_KEYS = {
    "_meta", "persona_id", "patient_id", "mongo_patient_id", "token", "auth_token",
    "jwt", "url", "image_url", "report_url", "pdf_url", "avatar",
}
_JWT_RE = re.compile(r"eyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+")
_DOCTOR_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TITLE_RE = re.compile(r"\b(mr|mrs|ms|miss|dr|doctor|patient|sir|madam)\b\.?", re.I)


def _is_empty(v) -> bool:
    return v is None or v == "" or v == {} or v == []


def clean_persona_dict(obj):
    """Recursively strips URLs, JWTs, ids and metadata. Keeps legitimate 0 / False values."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _DROP_KEYS:
                continue
            cv = clean_persona_dict(v)
            if not _is_empty(cv):
                out[k] = cv
        return out
    if isinstance(obj, list):
        items = [clean_persona_dict(i) for i in obj]
        return [i for i in items if not _is_empty(i)]
    if isinstance(obj, str):
        return _JWT_RE.sub("", _URL_RE.sub("", obj)).strip()
    return obj


def slice_patient_persona(raw_data: dict, max_chars: int = 2500) -> dict:
    """
    Persona Slicing Optimization (Document Section 4.6):
    Constructs a compact, high-density clinical slice for Gemini instead of
    transmitting the entire multi-kilobyte persona.
    Preserves all clinically safety-critical fields:
      - Demographics (name, age, gender, date_of_birth)
      - Anthropometry & Body Composition (weight_kg, height_cm, bmi, bmr)
      - Vitals & Face Scan Extraction (pulse_rate, respiration_rate, spo2)
      - Labs & Screening Estimates (estimated HbA1c, hemoglobin, risk scores)
      - Confirmed Diagnoses vs Screening Risks (Zero Hallucination)
      - Active Medications (exact dosages and frequencies)
      - Allergies & Care Program
    """
    if not isinstance(raw_data, dict) or not raw_data:
        return {"status": "no_record_found"}

    p = raw_data.get("persona", raw_data)
    if isinstance(p, dict) and isinstance(p.get("data"), dict):
        p = p["data"]
    if not isinstance(p, dict):
        return {"summary": str(p)[:400]}

    slice_data = {}

    # 1. Demographics
    identity = p.get("identity") or p.get("patient") or p.get("user") or {}
    demo = {}
    if isinstance(identity, dict):
        fn = identity.get("first_name") or identity.get("firstName") or ""
        ln = identity.get("last_name") or identity.get("lastName") or ""
        name = f"{fn} {ln}".strip() or identity.get("name") or identity.get("full_name") or ""
        if name:
            demo["name"] = name
        age = identity.get("age_years") or identity.get("age")
        if age:
            demo["age"] = age
        gender = identity.get("gender") or identity.get("sex")
        if gender:
            demo["gender"] = gender
        dob = identity.get("date_of_birth") or identity.get("dob")
        if dob:
            demo["date_of_birth"] = dob
        if demo:
            slice_data["demographics"] = demo

    # 2. Anthropometry & Body Composition (Weight, Height, BMI, BMR)
    anth = identity.get("anthropometry") if isinstance(identity, dict) else {}
    wt_meas = p.get("weight_and_composition_profile", {}).get("latest_measurement") if isinstance(p.get("weight_and_composition_profile"), dict) else {}
    body_comp = {}
    wt = (anth.get("weight_kg") if isinstance(anth, dict) else None) or (wt_meas.get("weight_kg") if isinstance(wt_meas, dict) else None)
    if wt:
        body_comp["weight"] = f"{wt} kg"
    ht = anth.get("height_cm") if isinstance(anth, dict) else None
    if ht:
        body_comp["height"] = f"{ht} cm"
    bmi = (anth.get("bmi") if isinstance(anth, dict) else None) or (wt_meas.get("bmi") if isinstance(wt_meas, dict) else None)
    bmi_cat = (anth.get("bmi_category") if isinstance(anth, dict) else None) or (wt_meas.get("bmi_category") if isinstance(wt_meas, dict) else None)
    if bmi:
        body_comp["bmi"] = f"{bmi} ({bmi_cat})" if bmi_cat else str(bmi)
    bmr = anth.get("bmr_kcal") if isinstance(anth, dict) else None
    if bmr:
        body_comp["bmr"] = f"{bmr} kcal"
    m_cal = anth.get("maintenance_calories_kcal") if isinstance(anth, dict) else None
    if m_cal:
        body_comp["maintenance_calories"] = f"{m_cal} kcal"
    wl_cal = anth.get("weight_loss_calories_kcal") if isinstance(anth, dict) else None
    if wl_cal:
        body_comp["weight_loss_calories"] = f"{wl_cal} kcal"
    fat = (anth.get("body_fat_percent") if isinstance(anth, dict) else None) or (wt_meas.get("body_fat_percent") if isinstance(wt_meas, dict) else None)
    if fat and float(fat) > 0:
        body_comp["body_fat"] = f"{fat}%"
    muscle = (anth.get("muscle_mass_kg") if isinstance(anth, dict) else None) or (wt_meas.get("muscle_mass_kg") if isinstance(wt_meas, dict) else None)
    if muscle and float(muscle) > 0:
        body_comp["muscle_mass"] = f"{muscle} kg"
    if body_comp:
        slice_data["body_composition"] = body_comp

    # 3. Vitals (clean & compact) & Face Scan Extraction
    clean_vitals = {}
    vitals = p.get("vitals") or p.get("vital_signs") or {}
    if isinstance(vitals, dict) and vitals:
        for k in ("blood_pressure", "bp", "systolic_bp", "diastolic_bp", "heart_rate", "pulse",
                  "weight", "weight_kg", "bmi", "blood_glucose", "random_blood_sugar",
                  "fasting_blood_sugar", "hba1c", "spo2", "temperature"):
            v = vitals.get(k)
            if v is not None and v != "":
                clean_vitals[k] = v.get("value") if isinstance(v, dict) else v

    # Direct Blood Pressure Profile
    bp_root = p.get("blood_pressure_profile") if isinstance(p.get("blood_pressure_profile"), dict) else {}
    bp_prof = bp_root.get("last_valid_reading") or bp_root.get("latest_measurement") or {}
    if isinstance(bp_prof, dict) and bp_prof:
        sys_bp = bp_prof.get("systolic") or bp_prof.get("systolic_bp")
        dia_bp = bp_prof.get("diastolic") or bp_prof.get("diastolic_bp")
        if sys_bp and dia_bp:
            bp_status = f" ({bp_prof.get('status')})" if bp_prof.get("status") else ""
            clean_vitals["blood_pressure"] = f"{sys_bp}/{dia_bp} mmHg{bp_status}"

    # Direct Glucometer Profile
    gluc_prof = p.get("glucometer_profile", {}) if isinstance(p.get("glucometer_profile"), dict) else {}
    if isinstance(gluc_prof, dict) and gluc_prof:
        latest_g = gluc_prof.get("last_reading") or gluc_prof.get("latest_reading") or gluc_prof.get("latest_measurement")
        if isinstance(latest_g, dict):
            gv = latest_g.get("value_mgdl") or latest_g.get("glucose_mg_dl") or latest_g.get("value")
            meal = latest_g.get("slot") or latest_g.get("meal_tag") or latest_g.get("type") or ""
            if gv:
                clean_vitals["glucometer_glucose"] = f"{gv} mg/dL ({meal})".strip() if meal else f"{gv} mg/dL"
        elif gluc_prof.get("fasting_glucose"):
            clean_vitals["fasting_glucose"] = f"{gluc_prof.get('fasting_glucose')} mg/dL"
        g_avgs = gluc_prof.get("averages_mgdl") if isinstance(gluc_prof.get("averages_mgdl"), dict) else {}
        if g_avgs.get("all_available"):
            clean_vitals["glucometer_avg_all_time"] = f"{round(float(g_avgs['all_available']), 1)} mg/dL"

    face_scan = p.get("face_scan_profile", {}).get("latest_scan") if isinstance(p.get("face_scan_profile"), dict) else {}
    if isinstance(face_scan, dict) and face_scan:
        f_vitals = face_scan.get("vital_signs_extracted") or {}
        if isinstance(f_vitals, dict):
            if f_vitals.get("pulse_rate_bpm"):
                clean_vitals["pulse_rate"] = f"{f_vitals.get('pulse_rate_bpm')} bpm"
            if f_vitals.get("oxygen_saturation_percent"):
                clean_vitals["spo2"] = f"{f_vitals.get('oxygen_saturation_percent')}%"
            if f_vitals.get("respiration_rate_rpm"):
                clean_vitals["respiration_rate"] = f"{f_vitals.get('respiration_rate_rpm')} rpm"
    if clean_vitals:
        slice_data["vitals"] = clean_vitals

    # 4. Lab Results & Screening Estimates
    key_labs = {}
    if isinstance(face_scan, dict) and face_scan:
        f_labs = face_scan.get("lab_estimates") or {}
        if isinstance(f_labs, dict):
            if f_labs.get("hba1c_percent"):
                key_labs["estimated_hba1c_face_scan"] = f"{f_labs.get('hba1c_percent')}%"
            if f_labs.get("hemoglobin_gdl"):
                key_labs["hemoglobin_face_scan"] = f"{f_labs.get('hemoglobin_gdl')} g/dL"
        f_risks = face_scan.get("risk_scores") or {}
        if isinstance(f_risks, dict):
            risks_summary = []
            for rk, rv in f_risks.items():
                if rv:
                    risks_summary.append(f"{rk.replace('_', ' ').title()}: {rv}")
            if risks_summary:
                key_labs["screening_risk_scores"] = risks_summary
            if f_risks.get("diabetes_risk"):
                key_labs["diabetes_screening_risk"] = f_risks.get("diabetes_risk")
            if f_risks.get("hypertension_risk"):
                key_labs["hypertension_screening_risk"] = f_risks.get("hypertension_risk")
        stress = face_scan.get("stress_metrics") or {}
        if isinstance(stress, dict) and stress.get("stress_level"):
            key_labs["stress_level"] = stress.get("stress_level")
            if stress.get("stress_index") is not None:
                key_labs["stress_index"] = stress.get("stress_index")
        wellness = face_scan.get("wellness_metrics") or {}
        if isinstance(wellness, dict) and wellness.get("wellness_level"):
            key_labs["wellness_level"] = wellness.get("wellness_level")
            if wellness.get("wellness_index") is not None:
                key_labs["wellness_index"] = wellness.get("wellness_index")
        hrv = face_scan.get("hrv_metrics") or {}
        if isinstance(hrv, dict) and hrv:
            hrv_clean = {hk: hrv[hk] for hk in ("sdnn", "rmssd", "prq", "lf_hf_ratio") if hrv.get(hk) is not None}
            if hrv_clean:
                key_labs["hrv_metrics"] = hrv_clean
        auto = face_scan.get("autonomic_balance") or {}
        if isinstance(auto, dict) and auto:
            auto_clean = {ak: auto[ak] for ak in ("pns_zone", "sns_zone") if auto.get(ak)}
            if auto_clean:
                key_labs["autonomic_balance"] = auto_clean

    labs_prof = p.get("lab_results_profile") or {}
    latest_report = labs_prof.get("latest_report") if isinstance(labs_prof, dict) else {}
    cgm = p.get("cgm_metrics") or p.get("cgm") or p.get("cgm_profile") or {}
    labs_list = p.get("lab_reports") or p.get("labs") or []

    if isinstance(cgm, dict) and cgm:
        r7 = cgm.get("rolling_7_day") if isinstance(cgm.get("rolling_7_day"), dict) else {}
        avg_g = cgm.get("average_glucose") or cgm.get("mean_glucose") or r7.get("average_glucose_mgdl")
        if avg_g:
            key_labs["cgm_average_glucose"] = f"{avg_g} mg/dL"
        tir = cgm.get("time_in_range_percent") or cgm.get("time_in_range") or r7.get("tir_percent")
        if tir is not None:
            key_labs["cgm_tir_raw"] = tir
        if r7.get("tar_level1_percent") is not None:
            key_labs["cgm_tar_level1_pct"] = r7.get("tar_level1_percent")
        if r7.get("tbr_level1_percent") is not None:
            key_labs["cgm_tbr_level1_pct"] = r7.get("tbr_level1_percent")
        sensor = cgm.get("active_sensor") if isinstance(cgm.get("active_sensor"), dict) else {}
        if sensor.get("connection_status"):
            key_labs["cgm_sensor_status"] = sensor.get("connection_status")
        if sensor.get("last_reading_mgdl") is not None:
            key_labs["cgm_last_reading_mgdl"] = sensor.get("last_reading_mgdl")

    if isinstance(latest_report, dict) and latest_report:
        if latest_report.get("report_date"):
            key_labs["latest_report_date"] = latest_report.get("report_date")
        for cat in ("glucose", "diabetes", "hematology", "lipids", "kidney", "renal", "electrolytes"):
            cat_obj = latest_report.get(cat)
            if isinstance(cat_obj, dict):
                for lk, lv in cat_obj.items():
                    val = lv.get("value") if isinstance(lv, dict) else lv
                    unit = lv.get("unit") if isinstance(lv, dict) else ""
                    if val is not None and val != "":
                        key_labs[lk] = f"{val} {unit}".strip() if unit else val
    elif isinstance(labs_list, list) and labs_list:
        for lab in labs_list[:3]:
            if isinstance(lab, dict):
                test = lab.get("test_name") or lab.get("name") or "test"
                val = lab.get("value") or lab.get("result")
                unit = lab.get("unit") or ""
                dt = lab.get("date") or ""
                if val:
                    key_labs[test] = f"{val} {unit}".strip() + (f" ({dt})" if dt else "")

    if key_labs:
        slice_data["labs_and_screening"] = key_labs
    else:
        slice_data["labs_and_screening"] = "No formal lab reports or CGM on file"

    # 5. Clinical Context & Confirmed Diagnoses (Anti-Hallucination Guard)
    clin_ctx = p.get("clinical_context") if isinstance(p.get("clinical_context"), dict) else {}
    diag_list = clin_ctx.get("diagnoses") or p.get("diagnoses") or p.get("chronic_conditions") or []
    if isinstance(diag_list, list) and diag_list:
        slice_data["confirmed_diagnoses"] = [str(c).strip() for c in diag_list[:5] if c]
    else:
        is_diab = clin_ctx.get("is_diabetic", False)
        is_htn = clin_ctx.get("is_hypertensive", False)
        slice_data["confirmed_diagnoses"] = f"None recorded on file (is_diabetic={is_diab}, is_hypertensive={is_htn}). Screening risk is NOT a confirmed diagnosis."

    comorb = clin_ctx.get("comorbidities") or []
    if isinstance(comorb, list) and any(comorb):
        slice_data["comorbidities"] = [str(c).strip() for c in comorb[:5] if c]

    allergies = clin_ctx.get("allergies_and_restrictions") or p.get("allergies") or p.get("known_allergies") or []
    if allergies and isinstance(allergies, list) and any(allergies):
        slice_data["allergies"] = [str(a).strip() for a in allergies[:5] if a]
    else:
        slice_data["allergies"] = "None recorded"

    symp_prof = p.get("symptoms_profile") if isinstance(p.get("symptoms_profile"), dict) else {}
    if symp_prof:
        symp_slice = {}
        if symp_prof.get("has_active_symptoms") is not None:
            symp_slice["has_active_symptoms"] = symp_prof.get("has_active_symptoms")
        latest_sym = symp_prof.get("latest_symptom_log")
        if isinstance(latest_sym, dict) and latest_sym:
            symp_slice["latest_symptom_log"] = {
                k: latest_sym[k] for k in ("symptoms", "severity", "notes", "logged_at") if latest_sym.get(k) not in (None, "")
            }
        if symp_slice:
            slice_data["symptoms"] = symp_slice

    # 6. Active Medications & Adherence
    meds_prof = p.get("medications_profile") or {}
    active_meds = meds_prof.get("active_medications") if isinstance(meds_prof, dict) else None
    active_meds = active_meds or p.get("medications") or p.get("current_medications") or []
    if isinstance(active_meds, list) and active_meds:
        med_slices = []
        for m in active_meds[:6]:
            if isinstance(m, dict):
                m_name = m.get("name") or m.get("medication_name") or m.get("drug_name") or "Medication"
                dose = m.get("dosage") or m.get("dose") or ""
                freq = m.get("frequency") or m.get("timing") or ""
                med_slices.append(f"{m_name} {dose} {freq}".strip())
            elif isinstance(m, str) and m.strip():
                med_slices.append(m.strip())
        if med_slices:
            slice_data["active_medications"] = med_slices
        else:
            slice_data["active_medications"] = "None recorded"
    else:
        slice_data["active_medications"] = "None recorded"
    if isinstance(meds_prof, dict):
        adh = meds_prof.get("adherence_all_time")
        if isinstance(adh, dict) and adh:
            slice_data["medication_adherence"] = adh
        inact = meds_prof.get("inactive_medications")
        if isinstance(inact, list) and inact:
            slice_data["inactive_medications"] = [
                f"{m.get('name', 'Medication')} ({m.get('reason_inactive', 'inactive')})"
                for m in inact[:4] if isinstance(m, dict) and m.get("name")
            ]

    # 7. Care Program, Doctor & Instructions
    care = p.get("care_team") if isinstance(p.get("care_team"), dict) else {}
    prog = care.get("current_program") if isinstance(care, dict) else {}
    if isinstance(prog, dict) and prog.get("program_name"):
        slice_data["care_program"] = prog.get("program_name")
    doc = care.get("assigned_doctor") if isinstance(care, dict) else {}
    if isinstance(doc, dict) and doc.get("name"):
        slice_data["assigned_doctor"] = doc.get("name")
    doc_instr = care.get("doctor_instructions") if isinstance(care, dict) else None
    if isinstance(doc_instr, list) and doc_instr:
        latest_instr = doc_instr[0].get("instruction") if isinstance(doc_instr[0], dict) else str(doc_instr[0])
        if latest_instr:
            slice_data["latest_doctor_instruction"] = str(latest_instr)[:200]
    cons_hist = care.get("consultation_history") if isinstance(care, dict) else None
    if isinstance(cons_hist, dict) and cons_hist:
        slice_data["consultations"] = {
            k: cons_hist[k] for k in ("total_count", "pending_count", "completed_count") if cons_hist.get(k) is not None
        }

    # 8. Emergency Flags
    meta = p.get("_meta") if isinstance(p.get("_meta"), dict) else {}
    em_flags = meta.get("emergency_flags") if isinstance(meta, dict) else {}
    if isinstance(em_flags, dict) and em_flags:
        slice_data["emergency_flags"] = em_flags

    # 9. Recent Summary Notes
    ns = p.get("narrative_summary") or {}
    summary_note = ns.get("short_summary") if isinstance(ns, dict) else (p.get("summary") or p.get("notes"))
    if summary_note:
        slice_data["clinical_summary"] = str(summary_note)[:300].strip()

    # 10. Nutrition & Last Logged Meal
    nut_prof = p.get("nutrition_profile") if isinstance(p.get("nutrition_profile"), dict) else {}
    if nut_prof:
        nut_slice = {}
        if nut_prof.get("total_food_logs") is not None:
            nut_slice["total_food_logs"] = nut_prof.get("total_food_logs")
        last_meal = nut_prof.get("last_logged_meal")
        if isinstance(last_meal, dict) and last_meal:
            meal_out = {
                k: last_meal[k]
                for k in ("meal_type", "meal_name", "logged_at", "quality_score")
                if last_meal.get(k) is not None
            }
            if isinstance(last_meal.get("macronutrients"), dict) and last_meal["macronutrients"]:
                meal_out["macronutrients"] = last_meal["macronutrients"]
            if isinstance(last_meal.get("glycemic_metrics"), dict) and last_meal["glycemic_metrics"]:
                meal_out["glycemic_metrics"] = last_meal["glycemic_metrics"]
            if meal_out:
                nut_slice["last_logged_meal"] = meal_out
        avg_7d = nut_prof.get("rolling_7_day_averages")
        if isinstance(avg_7d, dict) and avg_7d:
            nut_slice["rolling_7_day_averages"] = {
                k: v for k, v in avg_7d.items() if v is not None
            }
        if nut_slice:
            slice_data["nutrition"] = nut_slice

    # 11. Activity Profile
    act_prof = p.get("activity_profile") if isinstance(p.get("activity_profile"), dict) else {}
    if act_prof:
        act_slice = {}
        latest_act = act_prof.get("latest_activity")
        if isinstance(latest_act, dict) and latest_act:
            act_slice["latest_activity"] = {
                k: latest_act[k]
                for k in ("steps", "total_calories", "sleep_minutes", "activity_name", "source")
                if latest_act.get(k) is not None
            }
        if act_prof.get("total_activity_logs") is not None:
            act_slice["total_activity_logs"] = act_prof.get("total_activity_logs")
        if act_slice:
            slice_data["activity"] = act_slice

    serialized = json.dumps(slice_data, ensure_ascii=False)
    if len(serialized) > max_chars:
        return summarize_persona_for_tool_response(p)

    return slice_data if slice_data else clean_persona_dict(p)


def summarize_persona_for_tool_response(raw_data: dict) -> dict:
    """Compact fallback summary, used only if the full cleaned record is too large."""
    if not raw_data:
        return {"status": "no_record_found"}
    if not isinstance(raw_data, dict):
        return {"summary": str(raw_data)[:300]}

    p = raw_data.get("persona", raw_data)
    if isinstance(p, dict) and isinstance(p.get("data"), dict):
        p = p["data"]
    if not isinstance(p, dict):
        return {"summary": str(p)[:300]}

    identity = p.get("identity", {}) or {}
    vitals = p.get("vitals", {}) or {}
    cgm = p.get("cgm_metrics") or p.get("cgm") or p.get("cgm_profile") or {}
    labs_prof = p.get("lab_results_profile", {}) or {}
    latest_lab = labs_prof.get("latest_report", {}) if isinstance(labs_prof, dict) else {}
    labs = p.get("lab_reports") or p.get("labs") or []
    meds_prof = p.get("medications_profile", {}) or {}
    meds = meds_prof.get("active_medications") if isinstance(meds_prof, dict) else None
    meds = meds or p.get("medications") or []
    ns = p.get("narrative_summary")
    narrative = ns.get("short_summary") if isinstance(ns, dict) else None

    summary = {}
    if isinstance(identity, dict):
        name = f"{identity.get('first_name', '')} {identity.get('last_name', '')}".strip()
        if name:
            summary["patient_name"] = name
        if identity.get("age_years"):
            summary["age"] = identity.get("age_years")
        if identity.get("gender"):
            summary["gender"] = identity.get("gender")
    if vitals:
        summary["vitals"] = vitals
    if isinstance(cgm, dict) and cgm:
        summary["cgm_avg_glucose"] = cgm.get("average_glucose") or cgm.get("mean_glucose")
    if isinstance(latest_lab, dict) and latest_lab:
        lab_summary = {"report_name": latest_lab.get("report_name"), "report_date": latest_lab.get("report_date")}
        for cat in ["hematology", "lipids", "kidney", "glucose", "electrolytes"]:
            cat_data = latest_lab.get(cat)
            if isinstance(cat_data, dict) and cat_data:
                lab_summary[cat] = {k: (v.get("value") if isinstance(v, dict) else v) for k, v in cat_data.items() if v is not None}
        summary["latest_lab_report"] = lab_summary
    elif labs:
        summary["latest_labs"] = labs[:2] if isinstance(labs, list) else str(labs)[:200]
    if meds:
        summary["medications"] = meds[:5] if isinstance(meds, list) else str(meds)[:200]
    if narrative:
        summary["summary_notes"] = narrative
    nut_prof = p.get("nutrition_profile") or p.get("nutrition")
    if isinstance(nut_prof, dict) and nut_prof:
        last_meal = nut_prof.get("last_logged_meal")
        if isinstance(last_meal, dict) and last_meal:
            summary["last_logged_meal"] = {
                k: last_meal[k]
                for k in ("meal_type", "meal_name", "logged_at", "macronutrients", "glycemic_metrics", "quality_score")
                if last_meal.get(k) is not None
            }
    return summary if summary else clean_persona_dict(p)


def build_tool_patient_data(p_data: dict) -> dict:
    """Return a compact, lossless clinical dossier covering all 13 API 2 persona sections."""
    dossier = build_persona_context(p_data)
    return dossier if dossier else slice_patient_persona(p_data, max_chars=MAX_TOOL_RECORD_CHARS)


# ==========================================================
# PATIENT API 1 (roster) + API 2 (persona) + DOCTOR PERSONA
# ==========================================================
async def async_fetch_patient_list(doctor_id: str = None, force_refresh: bool = False, allow_network: bool = True):
    """Read or refresh one doctor's roster, sharing concurrent fetches."""
    if not doctor_id:
        logger.warning("async_fetch_patient_list called without doctor_id")
        return []
    if not allow_network:
        # Fast non-blocking cache-only read (RAM -> Redis) so session handshake never stalls on API 1.
        now = time.time()
        ts, cached = _roster_by_doctor.get(doctor_id, (0.0, []))
        expiry = _roster_expires_at_by_doctor.get(doctor_id, 0.0)
        if cached and expiry > now and (now - ts) < CACHE_TTL_ROSTER_S and not force_refresh:
            return cached
        redis_cached, redis_ttl = await redis_get_json_with_ttl(_redis_key("roster", doctor_id))
        if isinstance(redis_cached, list) and redis_cached and redis_ttl > 0:
            _roster_by_doctor[doctor_id] = (now, redis_cached)
            _roster_expires_at_by_doctor[doctor_id] = now + redis_ttl
            return redis_cached
        return []
    generation = _roster_fetch_generation.get(doctor_id, 0)
    lock = _roster_fetch_locks.get(doctor_id)
    if lock is None:
        lock = _roster_fetch_locks.setdefault(doctor_id, asyncio.Lock())
    async with lock:
        joined_completed_fetch = _roster_fetch_generation.get(doctor_id, 0) != generation
        # Only skip a fresh network call if the joined fetch actually succeeded ("ready" or "empty").
        # If the prior in-flight fetch failed/timed out, allow this caller to retry the network.
        joined_succeeded = joined_completed_fetch and _roster_status_by_doctor.get(doctor_id) in ("ready", "empty")
        return await _async_fetch_patient_list_locked(
            doctor_id,
            force_refresh=force_refresh and not joined_succeeded,
            allow_network=not joined_succeeded,
        )


async def _async_fetch_patient_list_locked(
    doctor_id: str, force_refresh: bool = False, allow_network: bool = True
):
    """API 1: this doctor's patient roster (per-doctor TTL cache)."""
    # `doctor_id` is retained as an optional override for deployments that map
    # each websocket doctor to a distinct roster API ID.
    now = time.time()
    ts, cached = _roster_by_doctor.get(doctor_id, (0.0, []))
    expiry = _roster_expires_at_by_doctor.get(doctor_id, 0.0)
    if cached and expiry > now and (now - ts) < CACHE_TTL_ROSTER_S and not force_refresh:
        _roster_status_by_doctor[doctor_id] = "ready"
        return cached
    redis_key = _redis_key("roster", doctor_id)
    redis_cached, redis_ttl = await redis_get_json_with_ttl(redis_key)
    redis_expiry = now + redis_ttl if redis_ttl > 0 else 0.0
    if isinstance(redis_cached, list) and redis_cached and redis_expiry > now and not force_refresh:
        _roster_by_doctor[doctor_id] = (now, redis_cached)
        _roster_expires_at_by_doctor[doctor_id] = redis_expiry
        _roster_status_by_doctor[doctor_id] = "ready"
        return redis_cached
    stale = cached if cached and expiry > now else (
        redis_cached if isinstance(redis_cached, list) and redis_expiry > now else []
    )
    stale_expiry = expiry if cached and expiry > now else redis_expiry
    if not allow_network:
        _roster_status_by_doctor[doctor_id] = "stale" if stale else "unavailable"
        return stale if stale_expiry > time.time() else []
    api1_started = time.perf_counter()
    api1_headers = {"accept": "application/json"}
    if PERSONA_HARDWARE_TOKEN:
        api1_headers["x-hardware-token"] = PERSONA_HARDWARE_TOKEN
    try:
        client = get_http_client()
        _metric_inc("api1_requests")
        resp = await client.get(
            f"{PATIENTS_API_BASE_URL}/{doctor_id}",
            headers=api1_headers,
            timeout=httpx.Timeout(API1_REQUEST_TIMEOUT_S, connect=3.0),
        )
        if resp.status_code == 200:
            data = resp.json()
            roster = _extract_patient_roster(data)
            if roster is None:
                _roster_status_by_doctor[doctor_id] = "invalid"
                logger.warning("API 1 response was incomplete or had an invalid roster shape")
            elif roster:
                fetched_at = time.time()
                _roster_by_doctor[doctor_id] = (fetched_at, roster)
                _roster_expires_at_by_doctor[doctor_id] = fetched_at + REDIS_ROSTER_TTL_S
                _roster_status_by_doctor[doctor_id] = "ready"
                await redis_set_json(redis_key, roster, REDIS_ROSTER_TTL_S)
                await _cache_explicit_persona_mappings(roster, doctor_id)
                logger.info(f"📋 API 1: doctor {doctor_id} has {len(roster)} patients")
                return roster
            elif stale:
                # Keep last-known data only until its original Redis expiry. An
                # authoritative empty response must never renew an old roster forever.
                _roster_status_by_doctor[doctor_id] = "stale"
                _roster_expires_at_by_doctor[doctor_id] = stale_expiry
                logger.warning("API 1 returned an empty roster; using the unexpired doctor-scoped cache without extending its TTL")
                return stale
            else:
                _roster_by_doctor.pop(doctor_id, None)
                _roster_expires_at_by_doctor.pop(doctor_id, None)
                await redis_delete(redis_key)
                _roster_status_by_doctor[doctor_id] = "empty"
                logger.warning("API 1 returned 200 but no patients")
        else:
            _roster_status_by_doctor[doctor_id] = "unavailable"
            _metric_inc("api1_failures")
            logger.warning(f"⚠️ API 1 returned status {resp.status_code} for doctor {doctor_id}")
    except Exception as e:
        _roster_status_by_doctor[doctor_id] = "stale" if stale else "unavailable"
        _metric_inc("api1_failures")
        logger.warning(
            "API 1 roster request failed after %.1fs (%s); %s",
            time.perf_counter() - api1_started,
            type(e).__name__,
            "using the still-valid cached roster" if stale else "no usable cached roster is available",
        )
    finally:
        _runtime_metrics["api1_last_latency_ms"] = round((time.perf_counter() - api1_started) * 1000, 1)
        _roster_fetch_generation[doctor_id] = _roster_fetch_generation.get(doctor_id, 0) + 1
    if stale and stale_expiry > time.time():
        _roster_by_doctor[doctor_id] = (time.time(), stale)
        _roster_expires_at_by_doctor[doctor_id] = stale_expiry
        return stale
    _roster_by_doctor.pop(doctor_id, None)
    _roster_expires_at_by_doctor.pop(doctor_id, None)
    if not stale:
        await redis_delete(redis_key)
    return []


async def async_fetch_patient_persona(patient_id: str, doctor_id: str = None, expected_record: dict = None):
    """Fetch/cache one persona and share concurrent requests for the same patient."""
    cache_id = f"{doctor_id or PATIENTS_API_DOCTOR_ID}:{patient_id}"
    lock = _persona_fetch_locks.get(cache_id)
    if lock is None:
        lock = _persona_fetch_locks.setdefault(cache_id, asyncio.Lock())
    async with lock:
        return await _async_fetch_patient_persona_locked(patient_id, doctor_id, expected_record)


async def _async_fetch_patient_persona_locked(patient_id: str, doctor_id: str = None, expected_record: dict = None):
    """Locked implementation of API 2 lookup; never caches an unverified identity."""
    cache_id = f"{doctor_id or 'direct'}:{patient_id}"
    # v2 intentionally bypasses older unverified Redis entries from prior builds.
    cache_key = _redis_key("persona-v2", cache_id)

    async def valid_for_row(persona):
        if not isinstance(persona, dict) or not persona:
            return False
        return expected_record is None or _persona_matches_record(persona, expected_record)

    hit = _persona_by_id.get(cache_id)
    if hit and (time.time() - hit[0]) < CACHE_TTL_PERSONA_S:
        if await valid_for_row(hit[1]):
            _persona_status_by_id[cache_id] = 200
            return hit[1]
        _persona_by_id.pop(cache_id, None)

    redis_hit = await redis_get_json(cache_key)
    if isinstance(redis_hit, dict) and redis_hit:
        if await valid_for_row(redis_hit):
            _persona_by_id[cache_id] = (time.time(), redis_hit)
            _persona_status_by_id[cache_id] = 200
            return redis_hit
        await redis_delete(cache_key)

    client = get_http_client()
    headers = {"accept": "*/*"}
    if PERSONA_HARDWARE_TOKEN:
        headers["x-hardware-token"] = PERSONA_HARDWARE_TOKEN
    for attempt in range(1, API2_MAX_ATTEMPTS + 1):
        api2_started = time.perf_counter()
        try:
            _metric_inc("api2_requests")
            resp = await client.get(
                f"{PERSONA_API_BASE_URL}/{patient_id}",
                headers=headers,
                timeout=httpx.Timeout(API2_REQUEST_TIMEOUT_S, connect=3.0),
            )
            _runtime_metrics["api2_last_latency_ms"] = round((time.perf_counter() - api2_started) * 1000, 1)
        except Exception as e:
            _persona_status_by_id[cache_id] = "error"
            if attempt < API2_MAX_ATTEMPTS:
                _metric_inc("api2_retries")
                logger.warning("⚠️ API 2 fetch error (%s); retrying once", type(e).__name__)
                await asyncio.sleep(0.25 * attempt)
                continue
            _metric_inc("api2_failures")
            logger.warning(f"⚠️ API 2 fetch error: {type(e).__name__}")
            return {}

        if resp.status_code == 200:
            try:
                data = resp.json()
            except Exception as e:
                _persona_status_by_id[cache_id] = "invalid_payload"
                _metric_inc("api2_failures")
                logger.warning("⚠️ API 2 returned HTTP 200 with invalid JSON (%s)", type(e).__name__)
                return {}
            persona = _extract_persona_payload(data)
            if not persona:
                _persona_status_by_id[cache_id] = "invalid_payload"
                logger.warning("API 2 returned HTTP 200 without a usable persona object")
                return {}
            if not await valid_for_row(persona):
                _persona_status_by_id[cache_id] = "identity_mismatch"
                logger.error("API 2 persona identity did not match the selected API 1 patient; refusing to cache/use it")
                return {}
            _persona_status_by_id[cache_id] = 200
            _persona_by_id[cache_id] = (time.time(), persona)
            await redis_set_json(cache_key, persona, CACHE_TTL_PERSONA_S)
            return persona

        _persona_status_by_id[cache_id] = resp.status_code
        if resp.status_code == 404:
            # A stale persona must never mask a missing assignment/ID mapping.
            _persona_by_id.pop(cache_id, None)
            await redis_delete(cache_key)
        logger.warning(f"⚠️ API 2 returned status {resp.status_code} for the matched patient")
        if resp.status_code in (408, 429) or 500 <= resp.status_code < 600:
            if attempt < API2_MAX_ATTEMPTS:
                _metric_inc("api2_retries")
                logger.warning("API 2 transient status %s; retrying once", resp.status_code)
                await asyncio.sleep(0.25 * attempt)
                continue
        _metric_inc("api2_failures")
        return {}
    return {}


async def async_fetch_doctor_persona(
    doctor_id: str = None,
    target_date: str = None,
    force_refresh: bool = False,
    allow_network: bool = True,
) -> dict:
    """Fetch and cache doctor persona and daily consultations once per day per doctor."""
    if not doctor_id:
        return {}
    doctor_id = doctor_id.strip()
    target_date = (target_date or get_today_date_str()).strip()
    cache_id = f"{doctor_id}:{target_date}"
    now = time.time()

    # 1. Check in-memory daily cache (loaded once per day)
    if not force_refresh:
        hit = _doctor_persona_by_day.get(cache_id)
        if hit and (now - hit[0]) < REDIS_DOCTOR_PERSONA_TTL_S:
            return hit[1]

    # 2. Check Redis daily cache
    redis_key = _redis_key("doctor-persona", cache_id)
    if not force_refresh:
        redis_cached, redis_ttl = await redis_get_json_with_ttl(redis_key)
        if isinstance(redis_cached, dict) and redis_cached and redis_ttl > 0:
            _doctor_persona_by_day[cache_id] = (now, redis_cached)
            return redis_cached

    if not allow_network:
        hit = _doctor_persona_by_day.get(cache_id)
        return hit[1] if hit else {}

    # 3. Share one in-flight fetch per doctor per day
    lock = _doctor_persona_locks.get(cache_id)
    if lock is None:
        lock = _doctor_persona_locks.setdefault(cache_id, asyncio.Lock())

    async with lock:
        # Re-check inside lock
        if not force_refresh:
            hit = _doctor_persona_by_day.get(cache_id)
            if hit and (time.time() - hit[0]) < REDIS_DOCTOR_PERSONA_TTL_S:
                return hit[1]
            redis_cached, redis_ttl = await redis_get_json_with_ttl(redis_key)
            if isinstance(redis_cached, dict) and redis_cached and redis_ttl > 0:
                _doctor_persona_by_day[cache_id] = (time.time(), redis_cached)
                return redis_cached

        endpoint = f"{DOCTOR_PERSONA_API_BASE_URL.rstrip('/')}/{doctor_id}/persona/hardware"
        endpoints_to_try = [endpoint]
        if "200.97.162.162" in endpoint:
            endpoints_to_try.append(f"https://ychat-be.yhealth.me/agent/doctor-chat/{doctor_id}/persona/hardware")
        elif "localhost" in endpoint:
            endpoints_to_try.append(f"https://ychat-be.yhealth.me/agent/doctor-chat/{doctor_id}/persona/hardware")
        elif "ychat-be.yhealth.me" in endpoint:
            endpoints_to_try.append(f"http://200.97.162.162:8000/agent/doctor-chat/{doctor_id}/persona/hardware")

        headers = {
            "accept": "*/*",
            "Content-Type": "application/json",
        }
        if PERSONA_HARDWARE_TOKEN:
            headers["x-hardware-token"] = PERSONA_HARDWARE_TOKEN

        client = get_http_client()
        logger.info(f"🌐 Fetching daily doctor persona from API: doctor={doctor_id}, date={target_date}")
        for ep in endpoints_to_try:
            try:
                resp = await client.post(
                    ep,
                    headers=headers,
                    json={"date": target_date},
                    timeout=httpx.Timeout(10.0, connect=3.0),
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        consults = data.get("today_consultations") or data.get("consultations") or []
                        _doctor_persona_by_day[cache_id] = (time.time(), data)
                        await redis_set_json(redis_key, data, REDIS_DOCTOR_PERSONA_TTL_S)
                        logger.info(
                            f"👨‍⚕️ Cached daily doctor persona for {doctor_id} ({target_date}) from {ep}: "
                            f"{len(consults)} consultations, active_patients={data.get('active_patients_count', 'N/A')}"
                        )
                        return data
                logger.warning(f"⚠️ Doctor persona API ({ep}) returned status {resp.status_code} for doctor {doctor_id}")
            except Exception as e:
                logger.warning(f"⚠️ Doctor persona API fetch failed for {ep} ({doctor_id}): {type(e).__name__} - {e}")

        # Fallback to stale memory entry if present
        hit = _doctor_persona_by_day.get(cache_id)
        if hit:
            return hit[1]
        return {}


# ==========================================================
# PATIENT RESOLUTION & MATCHING HELPERS
# ==========================================================
def _patient_fields(p: dict):
    if not isinstance(p, dict):
        return "", "", None
    objects = [p]
    for key in ("patient", "persona", "identity", "user"):
        nested = p.get(key)
        if isinstance(nested, dict):
            objects.append(nested)
            for subkey in ("identity", "patient", "persona"):
                sub = nested.get(subkey)
                if isinstance(sub, dict):
                    objects.append(sub)

    def first_value(keys):
        return next((obj.get(key) for obj in objects for key in keys
                     if obj.get(key) is not None and str(obj.get(key)).strip()), None)

    fn = str(first_value(("first_name", "firstName", "given_name", "givenName")) or "").strip()
    ln = str(first_value(("last_name", "lastName", "family_name", "familyName")) or "").strip()
    display_name = first_value(("full_name", "fullName", "patient_name", "patientName", "name"))
    if display_name and (not fn or not ln):
        parts = str(display_name).strip().split()
        if parts:
            fn = fn or parts[0]
            ln = ln or " ".join(parts[1:])
    pid = _explicit_persona_id(p) or _roster_row_id(p)
    return fn, ln, pid


def _explicit_persona_id(p: dict):
    """Get a documented API 2 ID field; generic top-level `id` is not explicit."""
    if not isinstance(p, dict):
        return None
    objects = [p]
    for key in ("patient", "persona", "identity", "user"):
        nested = p.get(key)
        if isinstance(nested, dict):
            objects.append(nested)
            for subkey in ("identity", "patient", "persona"):
                sub = nested.get(subkey)
                if isinstance(sub, dict):
                    objects.append(sub)
    explicit_keys = (
        "persona_id", "personaId", "patient_persona_id", "patientPersonaId",
        "persona_document_id", "personaDocumentId", "patient_id", "patientId",
        "mongo_patient_id",
    )
    for obj in objects:
        for key in explicit_keys:
            value = obj.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    # An embedded persona object is itself the persona document, so its own
    # _id/id is a valid API 2 identifier. A top-level generic row id is not.
    embedded = p.get("persona")
    if isinstance(embedded, dict):
        for key in ("_id", "id"):
            value = embedded.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return None


def _roster_row_id(p: dict):
    """Stable API 1 row identity, kept separate from a persona document ID."""
    if not isinstance(p, dict):
        return None
    nested_patient = p.get("patient") if isinstance(p.get("patient"), dict) else {}
    for obj in (p, nested_patient):
        keys = ("roster_id", "record_id", "_id", "id", "patient_id", "patientId") if obj is nested_patient else ("roster_id", "record_id", "_id", "id")
        for key in keys:
            value = obj.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return None


def _persona_map_key(doctor_id: str, roster_row_id: str) -> str:
    return _redis_key("persona-map-v1", doctor_id, roster_row_id)


async def _cache_explicit_persona_mappings(roster: list, doctor_id: str):
    """Persist only API 1's explicit row-to-persona mapping; never guess one."""
    for record in roster:
        row_id = _roster_row_id(record)
        persona_id = _explicit_persona_id(record)
        if row_id and persona_id:
            await redis_set_json(
                _persona_map_key(doctor_id, row_id),
                {"roster_id": row_id, "persona_id": persona_id, "source": "api1"},
                REDIS_PERSONA_MAP_TTL_S,
            )


def _normalize_name(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = _TITLE_RE.sub(" ", value)
    # Patient names contain letters; digits are reserved for exact patient IDs,
    # not for phone-based name search.
    value = re.sub(r"[^a-zA-Z\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip().casefold()


def _patient_name_key(record: dict) -> str:
    first, last, _ = _patient_fields(record)
    return _normalize_name(f"{first} {last}")


def _split_spoken_name_and_phone_last4(query: str):
    """Split a spoken name plus an explicit phone-ending phrase into safe parts."""
    raw = str(query or "").strip()
    phone_cue = re.search(
        r"\b(?:with\s+)?(?:the\s+)?(?:last\s+(?:four|4)|last|phone|mobile|number|digits?|ending|ends)\b",
        raw, re.I,
    )
    if not phone_cue:
        return raw, None
    digit_groups = re.findall(r"\d+", raw[phone_cue.start():])
    digits = "".join(digit_groups)
    last4 = digits[-4:] if len(digits) >= 4 else None
    name = raw[:phone_cue.start()]
    # Handle phrasing such as "Himanshu Loti, phone ending in 2495".
    name = re.sub(r"\b(with|and|whose|the|patient|record|number|no)\b", " ", name, flags=re.I)
    name = re.sub(r"\b(open|show|fetch|get|pull|up|records?|details?|for|of)\b", " ", name, flags=re.I)
    return re.sub(r"\s+", " ", name).strip(" ,.-"), last4


def _extract_persona_payload(data):
    if not isinstance(data, dict):
        return None
    if data.get("success") is False or str(data.get("status", "")).casefold() in {"error", "failed"}:
        return None
    persona = data.get("persona")
    if persona is None:
        persona = data.get("data")
    if isinstance(persona, dict) and isinstance(persona.get("persona"), dict):
        persona = persona["persona"]
    if persona is None:
        persona = data
    if not isinstance(persona, dict) or not persona:
        return None
    if not any(_patient_fields(persona)[:2]):
        # A 200 error envelope/session wrapper is not a clinical persona.
        return None
    return persona


def _persona_matches_record(persona: dict, record: dict) -> bool:
    """Verify API 2 belongs to the selected API 1 row without requiring a full name.

    API 2's identity payload may contain `first_name` and `patient_id` but omit
    `last_name`. The stable patient ID is authoritative in that case. If both
    services return name components, any conflicting component still rejects
    the payload. Name-only fallback requires an exact full-name match.
    """
    if not isinstance(persona, dict) or not isinstance(record, dict):
        return False

    expected_ids = {
        str(value).strip().casefold()
        for value in (_roster_row_id(record), _explicit_persona_id(record))
        if value is not None and str(value).strip()
    }
    returned_ids = {
        str(value).strip().casefold()
        for value in (_roster_row_id(persona), _explicit_persona_id(persona))
        if value is not None and str(value).strip()
    }
    id_match = bool(expected_ids & returned_ids)
    id_conflict = bool(expected_ids and returned_ids and not id_match)

    expected_first, expected_last, _ = _patient_fields(record)
    returned_first, returned_last, _ = _patient_fields(persona)
    first_matches = bool(
        expected_first and returned_first
        and _normalize_name(expected_first) == _normalize_name(returned_first)
    )
    last_matches = bool(
        expected_last and returned_last
        and _normalize_name(expected_last) == _normalize_name(returned_last)
    )
    component_conflict = bool(
        (expected_first and returned_first and not first_matches)
        or (expected_last and returned_last and not last_matches)
    )

    if id_conflict or component_conflict:
        logger.warning(
            "API 2 identity validation rejected payload (id_match=%s, id_conflict=%s, "
            "first_name_match=%s, last_name_match=%s, component_conflict=%s)",
            id_match, id_conflict, first_matches, last_matches, component_conflict,
        )
        return False
    if id_match:
        # Matching patient IDs are enough when API 2 omits part of the name.
        return True

    persona_name = _patient_name_key(persona)
    roster_name = _patient_name_key(record)
    return bool(persona_name and roster_name and persona_name == roster_name)


async def _persona_id_for_record(record: dict, doctor_id: str):
    row_id = _roster_row_id(record)
    explicit_id = _explicit_persona_id(record)
    if explicit_id:
        return explicit_id, "api1"
    if row_id:
        mapping = await redis_get_json(_persona_map_key(doctor_id, row_id))
        if (isinstance(mapping, dict)
                and str(mapping.get("roster_id", "")) == row_id
                and mapping.get("source") in {"api1", "verified_api2"}
                and mapping.get("persona_id")):
            return str(mapping["persona_id"]), str(mapping["source"])
    if row_id and PERSONA_ID_FALLBACK_TO_ROSTER_ID:
        return row_id, "roster_id_fallback"
    return None, "unmapped"


def _normalize_query(q: str) -> str:
    return _normalize_name(q)


def _patient_identifiers(p: dict, patient_id=None):
    """Collect exact-match IDs and phone fields from common API 1 shapes."""
    objects = [p]
    for key in ("identity", "patient", "user", "persona"):
        nested = p.get(key)
        if isinstance(nested, dict):
            objects.append(nested)
            identity = nested.get("identity")
            if isinstance(identity, dict):
                objects.append(identity)

    ids = [patient_id] if patient_id is not None else []
    phones = []
    for obj in objects:
        for key in ("_id", "id", "persona_id", "personaId", "patient_id", "patientId", "user_id", "userId", "mongo_patient_id"):
            value = obj.get(key)
            if value is not None:
                ids.append(value)
        for key in ("mobile", "phone", "phone_no", "phoneNo", "phone_number", "phoneNumber", "mobile_no", "mobileNo", "mobile_number", "mobileNumber", "contact_number", "contactNumber"):
            value = obj.get(key)
            if value is not None:
                phones.append(value)

    id_keys = {re.sub(r"[^a-z0-9]", "", str(value).casefold()) for value in ids}
    phone_keys = {re.sub(r"\D", "", str(value)) for value in phones}
    return {value for value in id_keys if value}, {value for value in phone_keys if value}


def _extract_patient_roster(data):
    """Return only a complete API 1 roster; never cache a truncated page as the full list."""
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return None
    if "patients" in data:
        roster = data.get("patients")
    elif "data" in data:
        roster = data.get("data")
    elif "patient_list" in data:
        roster = data.get("patient_list")
    else:
        return None
    if isinstance(roster, dict):
        if "patients" in roster:
            roster = roster.get("patients")
        elif "data" in roster:
            roster = roster.get("data")
        else:
            return None
    if not isinstance(roster, list):
        return None
    reported_total = data.get("total")
    if reported_total is not None:
        try:
            if int(reported_total) != len(roster):
                logger.warning("API 1 roster total does not match returned records; retaining the last complete cached roster")
                return None
        except (TypeError, ValueError):
            logger.warning("API 1 returned an invalid roster total; refusing to cache this response")
            return None
    return roster


def match_patients(roster: list, query: str) -> list:
    """Robust multi-tier patient matcher supporting full names, single names, distinct surnames, and phonetic voice transcriptions."""
    q = _normalize_query(query)
    query_id = re.sub(r"[^a-z0-9]", "", str(query or "").casefold())
    if not (q or len(query_id) >= 6) or not roster:
        return []

    rows = []
    for p in roster:
        fn, ln, pid = _patient_fields(p)
        ids, phones = _patient_identifiers(p, pid)
        name_key = _patient_name_key(p)
        row_id = _roster_row_id(p)
        rows.append((p, name_key, set(name_key.split()), pid, row_id, ids, phones))

    # 1. Exact ID match (>= 6 chars)
    chosen = [r for r in rows if len(query_id) >= 6 and query_id in r[5]]
    if chosen:
        return [r[0] for r in chosen]

    if not q:
        return []

    q_tokens = set(q.split())

    # 2. Exact full name match
    full_exact = [r for r in rows if r[1] == q]
    if full_exact:
        return [r[0] for r in full_exact]

    # 3. All query tokens match a subset of patient name tokens (e.g. "Anil" in "Anil Kharbanda", "Kharbanda" in "Anil Kharbanda")
    subset_matches = [r for r in rows if q_tokens and q_tokens.issubset(r[2])]
    if subset_matches:
        return [r[0] for r in subset_matches]

    # 4. Token overlap on distinct name tokens (length >= 4 chars, e.g. "Kharbanda" in "Sunil Kharbanda")
    distinct_overlap = []
    for r in rows:
        shared = {tok for tok in (q_tokens & r[2]) if len(tok) >= 4}
        if shared:
            distinct_overlap.append((r, len(shared)))
    if distinct_overlap:
        distinct_overlap.sort(key=lambda x: x[1], reverse=True)
        max_shared = distinct_overlap[0][1]
        best_overlap = [item[0] for item in distinct_overlap if item[1] == max_shared]
        if len(best_overlap) == 1:
            return [best_overlap[0][0]]
        return [r[0] for r in best_overlap]

    # 5. Substring / Root match (e.g. "banda" in "kharbanda")
    sub_matches = [r for r in rows if any(len(tok) >= 4 and (tok in r[1] or any(tok in name_tok for name_tok in r[2])) for tok in q_tokens)]
    if sub_matches:
        if len(sub_matches) == 1:
            return [sub_matches[0][0]]
        return [r[0] for r in sub_matches]

    # 6. Phonetic / Fuzzy fallback (edit distance <= 2 for voice transcription variations)
    fuzzy_matches = []
    for r in rows:
        for q_tok in q_tokens:
            if len(q_tok) < 4:
                continue
            for r_tok in r[2]:
                ratio = difflib.SequenceMatcher(None, q_tok, r_tok).ratio()
                if ratio >= 0.80:
                    fuzzy_matches.append((r, ratio))
    if fuzzy_matches:
        fuzzy_matches.sort(key=lambda x: x[1], reverse=True)
        top_ratio = fuzzy_matches[0][1]
        best_fuzzy = [item[0] for item in fuzzy_matches if item[1] >= top_ratio - 0.05]
        if len(best_fuzzy) == 1:
            return [best_fuzzy[0][0]]

    return []


def _phone_digits_for_record(record: dict) -> set:
    _, _, pid = _patient_fields(record)
    return _patient_identifiers(record, pid)[1]


async def _load_selected_patient(record: dict, doctor_id: str, connection_id: str, roster_id: str) -> dict:
    fn, ln, _ = _patient_fields(record)
    full = f"{fn} {ln}".strip()
    row_id = _roster_row_id(record)
    if not row_id:
        return {"status": "error", "message": "The matched roster record has no patient ID; do not fetch another patient's persona."}
    await delete_conversation_state(doctor_id, connection_id, "pending_patient")

    persona_id, id_source = await _persona_id_for_record(record, roster_id)
    if not persona_id:
        return {"status": "persona_not_found", "matched_patient": full,
                "message": "The patient matched API 1, but API 1 did not provide a persona ID and no verified ID mapping is cached. Do not use a sample or another patient's ID."}

    candidate_ids = [(persona_id, id_source)]
    if id_source == "roster_id_fallback":
        logger.info("No explicit API 2 persona ID/mapping in the roster; attempting the API 1 row ID per configured fallback")
    # If a previously verified Redis mapping has gone stale, try the row ID only
    # as a separate candidate and accept it only after API 2 identity validation.
    row_id_fallback = _roster_row_id(record)
    if id_source == "verified_api2" and PERSONA_ID_FALLBACK_TO_ROSTER_ID and row_id_fallback != persona_id:
        candidate_ids.append((row_id_fallback, "roster_id_fallback"))

    persona = {}
    resolved_id = None
    last_status = None
    for candidate_id, candidate_source in candidate_ids:
        persona = await async_fetch_patient_persona(candidate_id, roster_id, expected_record=record)
        last_status = _persona_status_by_id.get(f"{roster_id}:{candidate_id}")
        if persona:
            resolved_id = candidate_id
            id_source = candidate_source
            break
        if last_status == "identity_mismatch":
            if candidate_source == "verified_api2":
                await redis_delete(_persona_map_key(roster_id, row_id))
            return {"status": "persona_identity_mismatch", "matched_patient": full,
                    "message": "API 2 returned a persona whose patient identity does not match the selected roster patient. Refuse to read or use that data; the patient ID mapping must be checked."}
        if last_status == 404 and candidate_source == "verified_api2":
            await redis_delete(_persona_map_key(roster_id, row_id))

    if not persona:
        if last_status == 404:
            return {"status": "persona_not_found", "matched_patient": full,
                    "message": "The patient matched API 1, but API 2 returned 404 for the available patient ID. An API 1 persona_id or verified patient-to-persona mapping is required. Do not say the patient was missing from the roster."}
        return {"status": "error", "matched_patient": full,
                "message": "The patient matched, but their persona service timed out or is temporarily unavailable. Tell the doctor briefly that the record could not be fetched right now, and DO NOT retry load_patient_record in this turn."}

    await redis_set_json(
        _persona_map_key(roster_id, row_id),
        {"roster_id": row_id, "persona_id": resolved_id, "source": "verified_api2"},
        REDIS_PERSONA_MAP_TTL_S,
    )
    sliced = build_tool_patient_data(persona)
    bc = sliced.get("body_composition", {}) if isinstance(sliced.get("body_composition"), dict) else {}
    vt = sliced.get("vitals", {}) if isinstance(sliced.get("vitals"), dict) else {}
    ls = sliced.get("labs_and_screening", {}) if isinstance(sliced.get("labs_and_screening"), dict) else {}
    overview_parts = [f"Record loaded for {full}"]
    demo_bits = []
    if sliced.get("demographics", {}).get("age"):
        demo_bits.append(f"{sliced['demographics']['age']}yo")
    if sliced.get("demographics", {}).get("gender"):
        demo_bits.append(str(sliced["demographics"]["gender"]))
    if demo_bits:
        overview_parts.append(f"({', '.join(demo_bits)})")
    if bc.get("weight"):
        overview_parts.append(f"Weight: {bc['weight']}, Height: {bc.get('height', 'N/A')}, BMI: {bc.get('bmi', 'N/A')}")
    if vt:
        overview_parts.append(f"Vitals: Pulse {vt.get('pulse_rate', 'N/A')}, SpO2 {vt.get('spo2', 'N/A')}, Resp {vt.get('respiration_rate', 'N/A')}")
    if ls:
        risk_strs = []
        if ls.get("hemoglobin_face_scan"):
            risk_strs.append(f"Hemoglobin: {ls['hemoglobin_face_scan']}")
        if ls.get("diabetes_screening_risk"):
            risk_strs.append(f"Diabetes Risk: {ls['diabetes_screening_risk']}")
        if ls.get("hypertension_screening_risk"):
            risk_strs.append(f"Hypertension Risk: {ls['hypertension_screening_risk']}")
        if ls.get("estimated_hba1c_face_scan"):
            risk_strs.append(f"Est HbA1c: {ls['estimated_hba1c_face_scan']}")
        if risk_strs:
            overview_parts.append(f"Screening: {', '.join(risk_strs)}")
    overview_parts.append(f"Confirmed Diagnoses: {sliced.get('confirmed_diagnoses', 'None recorded')}")
    clinical_overview_str = ". ".join(overview_parts) + "."

    # Save comprehensive active patient state in Redis / RAM session fallback
    await set_conversation_state(doctor_id, connection_id, "active_patient", {
        "patient_id": row_id,
        "persona_id": resolved_id,
        "patient_name": full,
        "clinical_overview": clinical_overview_str,
        "patient_data": sliced,
        "persona_str": json.dumps(sliced, indent=2),
    }, REDIS_SESSION_TTL_S)
    logger.info(f"🧠 Saved active patient memory: '{full}' (session TTL: {REDIS_SESSION_TTL_S}s)")

    return {
        "status": "found",
        "matched_patient": full,
        "clinical_overview": clinical_overview_str,
        "patient_data": sliced,
    }


async def resolve_patient(name_query: str, doctor_id: str = None, connection_id: str = "") -> dict:
    """API 1 name match -> API 2 persona. Returns a tool-response dict for Gemini."""
    session_doctor_id = (doctor_id or "").strip()
    spoken_name, spoken_last4 = _split_spoken_name_and_phone_last4(name_query)
    digits_only = not re.search(r"[A-Za-z]", str(name_query or ""))
    # Gemini may package the spoken confirmation as another name-tool call.
    # If a duplicate-name choice is pending, route four digits to that choice.
    if digits_only and len(re.sub(r"\D", "", str(name_query or ""))) == 4:
        pending = await get_conversation_state(session_doctor_id, connection_id, "pending_patient")
        if pending:
            return await resolve_patient_by_phone_last4(name_query, session_doctor_id, connection_id)
    await delete_conversation_state(session_doctor_id, connection_id, "pending_patient")
    roster_id = (doctor_id or "").strip()
    roster = await async_fetch_patient_list(roster_id)
    if not roster:
        if _roster_status_by_doctor.get(roster_id) == "empty":
            return {
                "status": "empty_roster",
                "message": "API 1 returned an empty patient roster for this doctor. Explain that no patients are currently available in the roster and ask the doctor to have the roster assignment checked. Do not say that the spoken patient does not exist.",
            }
        return {"status": "error", "message": "The patient roster service is unavailable right now. Do not say the patient is missing."}

    matches = match_patients(roster, spoken_name)
    if not matches:
        if digits_only and len(re.sub(r"\D", "", str(name_query or ""))) >= 7:
            return {"status": "phone_requires_name",
                    "message": "Ask the doctor for the patient's name first. Phone digits are used only to distinguish patients with the same name."}
        logger.warning(f"⚠️ No patient matching '{spoken_name}'")
        return {
            "status": "not_found",
            "message": f"No exact patient matching '{spoken_name}'. Ask the doctor to repeat or spell the name.",
        }
    if spoken_last4:
        phone_matches = [record for record in matches if any(
            phone.endswith(spoken_last4) and len(phone) >= 4
            for phone in _phone_digits_for_record(record)
        )]
        if len(phone_matches) == 1:
            logger.info("Patient name and spoken phone last-four matched in one lookup turn")
            return await _load_selected_patient(phone_matches[0], session_doctor_id, connection_id, roster_id)
        if len(phone_matches) > 1:
            matches = phone_matches
        else:
            return {"status": "phone_not_matched",
                    "message": "The spoken name was understood, but those last four digits do not match its patient records. Ask the doctor to repeat the digits."}
    if len(matches) > 1:
        name_keys = {_patient_name_key(record) for record in matches}
        if len(name_keys) != 1 or not next(iter(name_keys), ""):
            return {"status": "name_incomplete", "candidate_count": len(matches),
                    "message": "The spoken name matches more than one differently named patient. Ask for the patient's full name; do not ask for phone digits yet."}
        if not connection_id:
            return {"status": "error", "message": "Cannot safely disambiguate without an active conversation."}
        candidate_ids = [_roster_row_id(p) for p in matches]
        if len(candidate_ids) != len(matches):
            return {"status": "error", "message": "A duplicate roster record is missing its patient ID, so it cannot be safely confirmed."}
        await set_conversation_state(session_doctor_id, connection_id, "pending_patient",
                                     {"roster_ids": candidate_ids, "name_key": next(iter(name_keys))},
                                     REDIS_PENDING_TTL_S)
        logger.info("Duplicate patient name detected; waiting for phone last-four confirmation")
        return {"status": "ambiguous", "candidate_count": len(matches),
                "message": "Ask the doctor to confirm the last four digits of the phone number. Do not reveal phone numbers."}

    return await _load_selected_patient(matches[0], session_doctor_id, connection_id, roster_id)


async def resolve_patient_by_phone_last4(last_four: str, doctor_id: str, connection_id: str) -> dict:
    digits = re.sub(r"\D", "", str(last_four or ""))
    if len(digits) != 4:
        return {"status": "invalid_last4", "message": "Ask for exactly the last four digits."}
    pending = await get_conversation_state(doctor_id, connection_id, "pending_patient")
    allowed_ids = set((pending or {}).get("roster_ids") or (pending or {}).get("patient_ids") or [])
    if len(allowed_ids) < 2 or not pending.get("name_key"):
        return {"status": "no_pending_match", "message": "There is no duplicate-name selection awaiting confirmation. Ask the doctor to say the patient name again."}
    roster_id = (doctor_id or "").strip()
    roster = await async_fetch_patient_list(roster_id)
    matches = []
    for record in roster:
        pid = _roster_row_id(record)
        phones = _phone_digits_for_record(record)
        if (pid in allowed_ids and _patient_name_key(record) == pending["name_key"]
                and any(phone.endswith(digits) and len(phone) >= 4 for phone in phones)):
            matches.append(record)
    if len(matches) == 1:
        return await _load_selected_patient(matches[0], doctor_id, connection_id, roster_id)
    if len(matches) > 1:
        return {"status": "ambiguous_last4", "candidate_count": len(matches),
                "message": "Those digits still match more than one candidate. Ask the doctor to repeat or provide a different identifier."}
    return {"status": "phone_not_matched", "message": "The digits did not match either candidate. Ask the doctor to repeat the last four digits."}
