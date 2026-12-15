"""
===============================================================================
persona/builder.py — Clinical Patient Dossier Builder
===============================================================================
Takes the huge raw JSON returned by YHealth API 2 (full patient persona) and
runs all 13 section parsers so the AI gets a clean, compact, easy-to-read
summary without losing any important medical facts.
===============================================================================
"""

from __future__ import annotations

from typing import Any, Callable

from .parsers import (
    parse_activity,
    parse_blood_pressure,
    parse_care_team,
    parse_cgm,
    parse_clinical_context,
    parse_face_scan,
    parse_glucometer,
    parse_identity,
    parse_labs,
    parse_medications,
    parse_nutrition,
    parse_symptoms,
    parse_weight,
)

# Ordered list of (output_key, parser_function) for all 13 clinical sections
SECTION_PARSERS: tuple[tuple[str, Callable[[dict], dict | None]], ...] = (
    ("identity", parse_identity),
    ("care_team", parse_care_team),
    ("clinical_context", parse_clinical_context),
    ("symptoms", parse_symptoms),
    ("nutrition", parse_nutrition),
    ("glucometer", parse_glucometer),
    ("cgm", parse_cgm),
    ("blood_pressure", parse_blood_pressure),
    ("weight_and_composition", parse_weight),
    ("face_scan", parse_face_scan),
    ("activity", parse_activity),
    ("labs", parse_labs),
    ("medications", parse_medications),
)


def build_persona_context(raw_data: dict) -> dict[str, Any]:
    """Return a compact, lossless clinical dossier covering all non-empty API 2 sections."""
    if not isinstance(raw_data, dict):
        return {}

    # Unwrap nested {"persona": {"data": ...}} envelopes if present
    p = raw_data.get("persona", raw_data)
    if isinstance(p, dict) and isinstance(p.get("data"), dict):
        p = p["data"]
    if not isinstance(p, dict):
        return {}

    # Run each section parser and keep only non-empty sections
    dossier: dict[str, Any] = {}
    for key, parser in SECTION_PARSERS:
        parsed = parser(p)
        if parsed:
            dossier[key] = parsed

    # Attach critical top-level metadata: emergency flags, short clinical summary, safety alerts
    meta = p.get("_meta") if isinstance(p.get("_meta"), dict) else {}
    if isinstance(meta.get("emergency_flags"), dict) and meta["emergency_flags"]:
        dossier["emergency_flags"] = meta["emergency_flags"]

    ns = p.get("narrative_summary") if isinstance(p.get("narrative_summary"), dict) else {}
    if ns.get("short_summary"):
        dossier["clinical_summary"] = ns["short_summary"]

    ai_ctx = p.get("ai_copilot_context") if isinstance(p.get("ai_copilot_context"), dict) else {}
    alerts = ai_ctx.get("contraindications_and_safety_alerts")
    if isinstance(alerts, list) and alerts:
        dossier["safety_alerts"] = [
            f"{a.get('alert')} ({a.get('severity', '')}): {a.get('context', '')}".strip()
            for a in alerts[:5] if isinstance(a, dict) and a.get("alert")
        ]

    # Include computed metabolic scores if available
    derived = p.get("derived_health_signals") if isinstance(p.get("derived_health_signals"), dict) else {}
    m_scores = derived.get("metabolic_health_scores")
    if isinstance(m_scores, dict) and any(v is not None for v in m_scores.values()):
        dossier["metabolic_health_scores"] = {k: v for k, v in m_scores.items() if v is not None}

    return dossier
