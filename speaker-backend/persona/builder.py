"""Builds a compact, lossless clinical persona dossier from all 13 API 2 sections."""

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

    p = raw_data.get("persona", raw_data)
    if isinstance(p, dict) and isinstance(p.get("data"), dict):
        p = p["data"]
    if not isinstance(p, dict):
        return {}

    dossier: dict[str, Any] = {}
    for key, parser in SECTION_PARSERS:
        parsed = parser(p)
        if parsed:
            dossier[key] = parsed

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

    derived = p.get("derived_health_signals") if isinstance(p.get("derived_health_signals"), dict) else {}
    m_scores = derived.get("metabolic_health_scores")
    if isinstance(m_scores, dict) and any(v is not None for v in m_scores.values()):
        dossier["metabolic_health_scores"] = {k: v for k, v in m_scores.items() if v is not None}

    return dossier
