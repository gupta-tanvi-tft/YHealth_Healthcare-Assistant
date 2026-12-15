"""
===============================================================================
persona/parsers.py — 13 Clinical Data Section Parsers
===============================================================================
Each `parse_*()` function extracts one clean medical category from the raw
API 2 patient JSON (identity, care team, diagnoses/allergies, symptoms, meals,
glucometer, CGM, blood pressure, weight, face scan, activity, labs, meds),
fixes corrupted/missing values where safe, and drops empty noise.
===============================================================================
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any


# Return `default` when a value is None, blank whitespace, or an empty list/dict
def _safe(val: Any, default: Any = None) -> Any:
    if val is None:
        return default
    if isinstance(val, str) and not val.strip():
        return default
    if isinstance(val, (list, dict)) and len(val) == 0:
        return default
    return val


# Convert a Unix timestamp (seconds) into a readable YYYY-MM-DD UTC date string
def _fmt_epoch(ts: Any) -> str | None:
    if not isinstance(ts, (int, float)) or ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return None


# Safely convert a value to float (rejecting booleans and non-numeric strings)
def _num(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def parse_identity(p: dict) -> dict | None:
    ident = p.get("identity") if isinstance(p.get("identity"), dict) else {}
    anth = ident.get("anthropometry") if isinstance(ident.get("anthropometry"), dict) else {}
    if not ident and not anth:
        return None

    fn = _safe(ident.get("first_name"), "")
    ln = _safe(ident.get("last_name"), "")
    name = f"{fn} {ln}".strip() or _safe(ident.get("name")) or _safe(p.get("name"))

    age = _safe(ident.get("age_years")) or _safe(ident.get("age"))
    if age is None:
        exec_sum = str((p.get("ai_copilot_context") or {}).get("executive_summary_for_llm") or "")
        m = re.search(r"\b(\d{1,3})-year-old\b|\bage\s+of\s+(\d{1,3})\b", exec_sum, re.I)
        if m:
            age = int(m.group(1) or m.group(2))

    gender = _safe(ident.get("gender"))
    dob = _safe(ident.get("date_of_birth"))
    # Skip encrypted DOB blobs (e.g. "OCcvNDYJSku/...")
    if isinstance(dob, str) and ("==" in dob or ":" in dob) and not re.match(r"^\d{2}/\d{2}/\d{4}$", dob):
        dob = None

    hematology = ((p.get("lab_results_profile") or {}).get("latest_report") or {}).get("hematology") or {}
    wt_latest = (p.get("weight_and_composition_profile") or {}).get("latest_measurement") or {}

    height = _num(anth.get("height_cm"))
    if height is None or height <= 0 or height > 300:
        lab_h = _num((hematology.get("height") or {}).get("value") if isinstance(hematology.get("height"), dict) else None)
        if lab_h and 0 < lab_h < 300:
            height = lab_h

    weight = _num(anth.get("weight_kg"))
    if weight is None or weight <= 0 or weight > 500:
        lab_w = _num((hematology.get("weight") or {}).get("value") if isinstance(hematology.get("weight"), dict) else None)
        if lab_w and 0 < lab_w < 500:
            weight = lab_w
        elif _num(wt_latest.get("weight_kg")) and 0 < _num(wt_latest.get("weight_kg")) < 500:
            weight = _num(wt_latest.get("weight_kg"))

    height_corrupted = height is not None and (height <= 0 or height > 300)
    weight_corrupted = weight is not None and (weight <= 0 or weight > 500)

    bmi = _num(anth.get("bmi")) or _num(wt_latest.get("bmi"))
    bmi_cat = _safe(anth.get("bmi_category")) or _safe(wt_latest.get("bmi_category"))
    if height_corrupted or weight_corrupted:
        bmi_cat = "Unverified (inconsistent anthropometry)"
    elif weight and height and 0 < height < 300:
        calc_bmi = round(weight / ((height / 100.0) ** 2), 1)
        if bmi is None or bmi == 0 or abs(bmi - calc_bmi) > 1.0:
            bmi = calc_bmi
            bmi_cat = "Underweight" if bmi < 18.5 else ("Normal" if bmi < 25.0 else ("Overweight" if bmi < 30.0 else "Obese"))

    bmr = _num(anth.get("bmr_kcal"))
    if (bmr is None or bmr < 800) and weight and height and not height_corrupted and not weight_corrupted and isinstance(age, (int, float)) and gender:
        is_male = str(gender).lower() == "male"
        bmr = round(10 * weight + 6.25 * height - 5 * float(age) + (5 if is_male else -161))

    out: dict[str, Any] = {}
    for k, v in (
        ("name", name), ("age", age), ("gender", gender), ("date_of_birth", dob),
        ("timezone", _safe(ident.get("timezone"))), ("language", _safe(ident.get("language"))),
    ):
        if v is not None:
            out[k] = v
    if height is not None:
        out["height_cm"] = f"Corrupted ({height})" if height_corrupted else round(height, 1)
    if weight is not None:
        out["weight_kg"] = f"Corrupted ({weight})" if weight_corrupted else round(weight, 1)
    if bmi:
        out["bmi"] = f"{bmi} ({bmi_cat})" if bmi_cat else bmi
    if bmr:
        out["bmr_kcal"] = int(bmr)
    for k in ("maintenance_calories_kcal", "weight_loss_calories_kcal"):
        if anth.get(k):
            out[k] = anth[k]
    return out or None


def parse_care_team(p: dict) -> dict | None:
    care = p.get("care_team") if isinstance(p.get("care_team"), dict) else {}
    if not care:
        return None
    out: dict[str, Any] = {}
    doc = care.get("assigned_doctor") if isinstance(care.get("assigned_doctor"), dict) else {}
    if doc.get("name"):
        spec = doc.get("specialization")
        out["assigned_doctor"] = f"{doc['name']} ({spec})" if spec else doc["name"]
    prog = care.get("current_program") if isinstance(care.get("current_program"), dict) else {}
    if prog.get("program_name"):
        ptype = prog.get("program_type")
        out["program"] = f"{prog['program_name']} ({ptype})" if ptype else prog["program_name"]
    notes = care.get("doctor_notes_latest")
    if isinstance(notes, dict) and notes.get("note"):
        out["latest_doctor_note"] = notes["note"]
    instrs = care.get("doctor_instructions")
    if isinstance(instrs, list) and instrs:
        out["doctor_instructions"] = [
            i.get("instruction") for i in instrs[:3] if isinstance(i, dict) and i.get("instruction")
        ]
    cons = care.get("consultation_history")
    if isinstance(cons, dict) and cons.get("total_count"):
        c_info: dict[str, Any] = {
            k: cons[k] for k in ("total_count", "pending_count", "completed_count") if cons.get(k) is not None
        }
        last_c = cons.get("last_completed_consultation")
        if isinstance(last_c, dict) and last_c.get("text_note"):
            c_info["last_note"] = last_c["text_note"]
        out["consultations"] = c_info
    rx = care.get("prescription_on_file")
    if isinstance(rx, dict) and rx.get("file_name"):
        out["prescription"] = f"{rx['file_name']} (by {rx.get('uploaded_by', 'unknown')})"
    if care.get("active_clinical_alerts"):
        out["active_clinical_alerts"] = care["active_clinical_alerts"]
    return out or None


def parse_clinical_context(p: dict) -> dict | None:
    ctx = p.get("clinical_context") if isinstance(p.get("clinical_context"), dict) else {}
    if not ctx:
        return None
    out: dict[str, Any] = {
        "is_diabetic": bool(ctx.get("is_diabetic", False)),
        "is_hypertensive": bool(ctx.get("is_hypertensive", False)),
    }
    diags = []
    for d in (ctx.get("diagnoses") or []):
        if isinstance(d, dict) and d.get("diagnosis") and str(d["diagnosis"]).lower() != "none":
            st = d.get("status")
            diags.append(f"{d['diagnosis']} ({st})" if st else d["diagnosis"])
        elif isinstance(d, str) and d.strip() and d.lower() != "none":
            diags.append(d.strip())
    out["diagnoses"] = diags if diags else "None recorded"

    allergies = []
    for a in (ctx.get("allergies_and_restrictions") or []):
        if isinstance(a, dict) and a.get("allergen") and str(a["allergen"]).lower() != "none":
            allergies.append(a["allergen"])
        elif isinstance(a, str) and a.strip() and a.lower() != "none":
            allergies.append(a.strip())
    out["allergies"] = allergies if allergies else "None recorded"

    for k in ("primary_goal", "health_goals", "comorbidities", "exercise_detail", "exercise_frequency", "diet_type", "lifestyle_notes"):
        v = _safe(ctx.get(k))
        if v is not None:
            out[k] = v
    return out


def parse_symptoms(p: dict) -> dict | None:
    sp = p.get("symptoms_profile") if isinstance(p.get("symptoms_profile"), dict) else {}
    if not sp:
        return None
    out: dict[str, Any] = {}
    for k in ("has_active_symptoms", "logs_30_day", "avg_severity_30_day", "max_severity_30_day"):
        if sp.get(k) is not None:
            out[k] = sp[k]
    latest = sp.get("latest_symptom_log")
    if isinstance(latest, dict) and latest:
        out["latest_log"] = {
            k: latest[k] for k in ("symptoms", "severity", "notes") if _safe(latest.get(k)) is not None
        }
        dt = _fmt_epoch(latest.get("logged_at"))
        if dt:
            out["latest_log"]["date"] = dt
    common = sp.get("most_common_symptoms")
    if isinstance(common, list) and common:
        out["most_common"] = [
            f"{c.get('symptom')} ({c.get('occurrences')}x, avg sev {c.get('avg_severity')})"
            for c in common[:6] if isinstance(c, dict) and c.get("symptom")
        ]
    return out or None


def parse_nutrition(p: dict) -> dict | None:
    np = p.get("nutrition_profile") if isinstance(p.get("nutrition_profile"), dict) else {}
    if not np:
        return None
    out: dict[str, Any] = {}
    if np.get("total_food_logs") is not None:
        out["total_food_logs"] = np["total_food_logs"]
    last_m = np.get("last_logged_meal")
    if isinstance(last_m, dict) and last_m:
        m_out: dict[str, Any] = {
            k: last_m[k] for k in ("meal_type", "meal_name", "quality_score") if last_m.get(k) is not None
        }
        dt = _fmt_epoch(last_m.get("logged_at"))
        if dt:
            m_out["date"] = dt
        if isinstance(last_m.get("macronutrients"), dict) and last_m["macronutrients"]:
            m_out["macros"] = {k: round(float(v), 1) for k, v in last_m["macronutrients"].items() if v is not None}
        if isinstance(last_m.get("glycemic_metrics"), dict) and last_m["glycemic_metrics"]:
            m_out["glycemic"] = last_m["glycemic_metrics"]
        out["last_logged_meal"] = m_out
    recent = np.get("recent_meals")
    if isinstance(recent, list) and len(recent) > 1:
        out["recent_meals"] = [
            f"{m.get('meal_type', 'meal')}: {m.get('meal_name')} ({round(float((m.get('macronutrients') or {}).get('calories', 0)), 0):.0f} kcal)"
            for m in recent[:5] if isinstance(m, dict) and m.get("meal_name")
        ]
    avg7 = np.get("rolling_7_day_averages")
    if isinstance(avg7, dict):
        clean_avg = {k: v for k, v in avg7.items() if v is not None}
        if clean_avg:
            out["rolling_7_day_averages"] = clean_avg
    r30 = np.get("rolling_30_day_summary")
    if isinstance(r30, dict):
        clean_30 = {k: v for k, v in r30.items() if v is not None}
        if clean_30:
            out["rolling_30_day_summary"] = clean_30
    for k in ("flagged_foods", "frequent_foods"):
        if _safe(np.get(k)):
            out[k] = np[k]
    return out or None


def parse_glucometer(p: dict) -> dict | None:
    gp = p.get("glucometer_profile") if isinstance(p.get("glucometer_profile"), dict) else {}
    if not gp:
        return None
    out: dict[str, Any] = {}
    last_r = gp.get("last_reading") or gp.get("latest_reading")
    if isinstance(last_r, dict) and last_r:
        val = last_r.get("value_mgdl") or last_r.get("glucose_mg_dl") or last_r.get("value")
        slot = last_r.get("slot") or last_r.get("meal_tag") or ""
        if val is not None:
            out["last_reading"] = f"{val} mg/dL ({slot})" if slot else f"{val} mg/dL"
    avgs = gp.get("averages_mgdl") if isinstance(gp.get("averages_mgdl"), dict) else {}
    clean_avgs = {k: round(float(v), 1) for k, v in avgs.items() if v is not None}
    if clean_avgs:
        out["averages_mgdl"] = clean_avgs
    slots = gp.get("slot_averages_all_time_mgdl")
    if isinstance(slots, dict) and slots:
        out["slot_averages_mgdl"] = {k: round(float(v), 1) for k, v in slots.items() if v is not None}
    flagged = gp.get("flagged_readings")
    if isinstance(flagged, list) and flagged:
        out["flagged_readings"] = [
            f"{f.get('flag')}: {f.get('value_mgdl')} mg/dL ({f.get('slot', '')})".strip()
            for f in flagged[:5] if isinstance(f, dict)
        ]
    for k in ("readings_total", "glucose_target_range"):
        if gp.get(k) is not None:
            out[k] = gp[k]
    return out or None


def parse_cgm(p: dict) -> dict | None:
    cp = p.get("cgm_profile") if isinstance(p.get("cgm_profile"), dict) else {}
    if not cp:
        return None
    out: dict[str, Any] = {}
    r7 = cp.get("rolling_7_day") if isinstance(cp.get("rolling_7_day"), dict) else {}
    clean_r7 = {k: v for k, v in r7.items() if v is not None}
    if clean_r7:
        out["rolling_7_day"] = clean_r7
    sensor = cp.get("active_sensor") if isinstance(cp.get("active_sensor"), dict) else {}
    if sensor:
        out["sensor"] = {
            k: sensor[k] for k in ("device_id", "connection_status", "last_reading_mgdl", "is_active")
            if sensor.get(k) is not None
        }
    for k in ("total_cgm_logs", "total_cgm_sessions", "control_classification"):
        if cp.get(k) is not None:
            out[k] = cp[k]
    return out or None


def parse_blood_pressure(p: dict) -> dict | None:
    bp = p.get("blood_pressure_profile") if isinstance(p.get("blood_pressure_profile"), dict) else {}
    if not bp:
        return None
    out: dict[str, Any] = {}
    last_r = bp.get("last_valid_reading") or bp.get("latest_measurement") or {}
    if isinstance(last_r, dict) and last_r.get("systolic") is not None and last_r.get("diastolic") is not None:
        sys_v, dia_v = int(last_r["systolic"]), int(last_r["diastolic"])
        invalid = sys_v > 250 or sys_v < 40 or dia_v > 150 or dia_v < 30
        status = last_r.get("status") or ""
        tag = f"{status}{' - INVALID' if invalid else ''}".strip()
        out["last_reading"] = f"{sys_v}/{dia_v} mmHg ({tag})" if tag else f"{sys_v}/{dia_v} mmHg"
        if invalid:
            lab_bp = (((p.get("lab_results_profile") or {}).get("latest_report") or {}).get("hematology") or {}).get("blood_pressure")
            if isinstance(lab_bp, dict) and lab_bp.get("value"):
                out["lab_bp_fallback"] = f"{lab_bp['value']} mmHg"
    prev_r = bp.get("previous_valid_reading")
    if isinstance(prev_r, dict) and prev_r.get("systolic") and prev_r.get("diastolic"):
        out["previous_reading"] = f"{prev_r['systolic']}/{prev_r['diastolic']} mmHg"
    if bp.get("target_range"):
        out["target_range"] = bp["target_range"]
    if bp.get("total_valid_readings") is not None:
        out["total_valid_readings"] = bp["total_valid_readings"]
    return out or None


def parse_weight(p: dict) -> dict | None:
    wp = p.get("weight_and_composition_profile") if isinstance(p.get("weight_and_composition_profile"), dict) else {}
    if not wp:
        return None
    out: dict[str, Any] = {}
    latest = wp.get("latest_measurement")
    if isinstance(latest, dict) and latest:
        out["latest"] = {k: v for k, v in latest.items() if v is not None and k != "measured_at"}
    trend = wp.get("trend_available")
    if isinstance(trend, dict):
        clean_t = {k: v for k, v in trend.items() if v is not None}
        if clean_t:
            out["trend"] = clean_t
    if wp.get("total_weight_logs") is not None:
        out["total_weight_logs"] = wp["total_weight_logs"]
    return out or None


def parse_face_scan(p: dict) -> dict | None:
    fp = p.get("face_scan_profile") if isinstance(p.get("face_scan_profile"), dict) else {}
    if not fp:
        return None
    out: dict[str, Any] = {}
    if fp.get("trend"):
        out["trend"] = fp["trend"]
    if fp.get("total_scans") is not None:
        out["total_scans"] = fp["total_scans"]
    latest = fp.get("latest_scan")
    if isinstance(latest, dict) and latest:
        scan: dict[str, Any] = {}
        for k in ("vital_signs_extracted", "blood_pressure", "lab_estimates", "risk_scores",
                  "stress_metrics", "wellness_metrics", "hrv_metrics", "autonomic_balance", "cardiac_metrics"):
            if _safe(latest.get(k)) is not None:
                scan[k] = latest[k]
        if scan:
            out["latest_scan"] = scan
    return out or None


def parse_activity(p: dict) -> dict | None:
    ap = p.get("activity_profile") if isinstance(p.get("activity_profile"), dict) else {}
    if not ap:
        return None
    out: dict[str, Any] = {}
    for k in ("latest_activity", "healthkit_latest", "weekly_summary", "total_activity_logs"):
        v = _safe(ap.get(k))
        if v is not None:
            if isinstance(v, dict):
                v = {ik: iv for ik, iv in v.items() if iv is not None and ik not in ("start_epoch", "end_epoch", "synced_at", "date_epoch", "activity_id")}
            if v:
                out[k] = v
    return out or None


def _compact_lab_report(rep: dict) -> dict:
    out: dict[str, Any] = {}
    for k in ("report_name", "report_date", "has_critical_values", "critical_flags"):
        if _safe(rep.get(k)) is not None:
            out[k] = rep[k]
    for cat in ("glucose", "diabetes", "hematology", "lipids", "kidney", "renal", "electrolytes"):
        cat_obj = rep.get(cat)
        if not isinstance(cat_obj, dict) or not cat_obj:
            continue
        items = {}
        for tk, tv in cat_obj.items():
            val = tv.get("value") if isinstance(tv, dict) else tv
            unit = tv.get("unit", "") if isinstance(tv, dict) else ""
            if val is None or val == "" or str(val).upper() == "NA":
                continue
            unit_str = "" if not unit or str(unit).upper() == "NA" else f" {unit}"
            items[tk] = f"{val}{unit_str}"
        if items:
            out[cat] = items
    return out


def parse_labs(p: dict) -> dict | None:
    lp = p.get("lab_results_profile") if isinstance(p.get("lab_results_profile"), dict) else {}
    if not lp:
        return None
    out: dict[str, Any] = {}
    if lp.get("total_uploaded") is not None:
        out["total_uploaded"] = lp["total_uploaded"]
    if isinstance(lp.get("latest_report"), dict) and lp["latest_report"]:
        out["latest_report"] = _compact_lab_report(lp["latest_report"])
    if isinstance(lp.get("previous_report_comparison"), dict) and lp["previous_report_comparison"]:
        out["previous_report"] = _compact_lab_report(lp["previous_report_comparison"])
    return out or None


def parse_medications(p: dict) -> dict | None:
    mp = p.get("medications_profile") if isinstance(p.get("medications_profile"), dict) else {}
    if not mp:
        return None
    out: dict[str, Any] = {}
    active = mp.get("active_medications") or []
    out["active_medications"] = [
        f"{m.get('name', 'Medication')} ({', '.join(x for x in [m.get('frequency'), ', '.join(m.get('intake_times') or [])] if x)})"
        if (m.get("frequency") or m.get("intake_times"))
        else m.get("name", "Medication")
        for m in active[:8] if isinstance(m, dict)
    ] if active else "None recorded"
    if isinstance(mp.get("adherence_all_time"), dict) and mp["adherence_all_time"]:
        out["adherence_all_time"] = mp["adherence_all_time"]
    if mp.get("adherence_trend"):
        out["adherence_trend"] = mp["adherence_trend"]
    inactive = mp.get("inactive_medications") or []
    if inactive:
        out["inactive_medications"] = [
            f"{m.get('name', 'Medication')} ({m.get('reason_inactive', 'inactive')})"
            for m in inactive[:4] if isinstance(m, dict) and m.get("name")
        ]
    return out
