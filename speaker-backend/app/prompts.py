"""
Layer: AI Prompt & Schema Builders (depends ONLY on ``app.config``).
Owns: IST ``part_of_day``, ``build_doctor_agent_prompt``, and Gemini Live
      function declarations (``build_live_tools``).
Called by: ``app.tools``, ``app.routes``, ``app.ws_gateway``, and ``server.py``.
"""

from app.config import (
    DEFAULT_DOCTOR_CLINIC,
    DEFAULT_DOCTOR_NAME,
    DEFAULT_DOCTOR_SPECIALIZATION,
    get_current_ist_datetime,
    get_today_date_str,
)


def part_of_day() -> str:
    """Return 'morning', 'afternoon', or 'evening' based on current IST hour.

    IST standard greeting breakdown:
    04:00 - 11:59: 'morning' ('Good morning' / 'सुप्रभात')
    12:00 - 16:59: 'afternoon' ('Good afternoon' / 'शुभ दोपहर' / 'नमस्कार')
    17:00 - 22:59: 'evening' ('Good evening' / 'शुभ संध्या')
    23:00 - 03:59: 'night' (night shift / late clinic hours)
    """
    h = get_current_ist_datetime().hour
    if 4 <= h < 12:
        return "morning"
    elif 12 <= h < 17:
        return "afternoon"
    else:
        return "evening"


def build_doctor_agent_prompt(
    doctor_name: str = None,
    specialization: str = None,
    clinic_name: str = None,
    patient_name: str = None,
    persona_str: str = None,
    doctor_persona: dict = None,
    patient_roster: list = None,
) -> str:
    # If dynamic doctor persona is provided, extract profile details
    if isinstance(doctor_persona, dict) and doctor_persona:
        doc_details = doctor_persona.get("doctor_details", {})
        if isinstance(doc_details, dict):
            fn = str(doc_details.get("first_name") or "").strip()
            ln = str(doc_details.get("last_name") or "").strip()
            if fn or ln:
                doctor_name = f"{fn} {ln}".strip()
            specialization = doc_details.get("specialization") or specialization
            clinics = doc_details.get("clinics", [])
            if clinics and isinstance(clinics, list) and isinstance(clinics[0], dict):
                clinic_name = clinics[0].get("name") or clinic_name

    doctor_name = doctor_name or DEFAULT_DOCTOR_NAME
    specialization = specialization or DEFAULT_DOCTOR_SPECIALIZATION
    clinic_name = clinic_name or DEFAULT_DOCTOR_CLINIC

    # Dynamic salutation based on doctor name (e.g. Dr. Samarth Gupta -> Dr. Gupta or Dr. Samarth Gupta)
    clean_doc_name = (doctor_name or "Doctor").strip()
    if clean_doc_name.lower() == "doctor" or clean_doc_name.lower().startswith("dr.") or clean_doc_name.lower().startswith("dr "):
        salutation = clean_doc_name
    else:
        salutation = f"Dr. {clean_doc_name}"
    salutation_upper = salutation.upper()

    # Real-Time Clock in IST
    ist_dt = get_current_ist_datetime()
    tod = part_of_day()
    hindi_tod = "सुप्रभात" if tod == "morning" else "शुभ दोपहर" if tod == "afternoon" else "शुभ संध्या"
    current_time_ist = ist_dt.strftime("%I:%M %p IST").lstrip("0")
    day_of_week = ist_dt.strftime("%A")

    consultations = []
    active_count = None
    consultation_date = get_today_date_str()
    if isinstance(doctor_persona, dict) and doctor_persona:
        consultations = doctor_persona.get("today_consultations") or doctor_persona.get("consultations") or []
        active_count = doctor_persona.get("active_patients_count")
        consultation_date = doctor_persona.get("date") or consultation_date

    if consultations:
        consultation_count = len(consultations)
        consultations_summary = f"     {consultation_count} consultations scheduled for today. Call get_doctor_consultations for details."
    else:
        consultations_summary = "     No consultations scheduled for today."

    # Format available patient roster for instant one-shot phonetic recognition
    roster_block = ""
    if isinstance(patient_roster, list) and patient_roster:
        roster_names = []
        for p in patient_roster:
            if isinstance(p, dict):
                p_fn = str(p.get("first_name") or "").strip()
                p_ln = str(p.get("last_name") or "").strip()
                p_name = str(p.get("name") or "").strip()
                full_n = f"{p_fn} {p_ln}".strip() if (p_fn or p_ln) else p_name
                if full_n and full_n not in roster_names:
                    roster_names.append(full_n)
            elif isinstance(p, str) and p.strip() and p.strip() not in roster_names:
                roster_names.append(p.strip())
        if roster_names:
            roster_str = ", ".join(roster_names[:200])
            roster_block = (
                f"AVAILABLE CLINIC PATIENT ROSTER ({len(roster_names)} patients):\n{roster_str}\n"
                "INSTANT ONE-SHOT PATIENT RECOGNITION DIRECTIVE:\n"
                f"When {salutation} mentions any patient (even partially, just first name, just last name, or with natural Indian accents), IMMEDIATELY call load_patient_record in that single turn. Do NOT ask 'Which patient?' or refuse even if a name is not visible above—always call load_patient_record.\n\n"
            )

    if patient_name and persona_str:
        patient_block = (
            f"ACTIVE PATIENT: {patient_name}\n"
            "PATIENT CLINICAL SLICE:\n"
            f"{persona_str}\n"
        )
    else:
        patient_block = (
            "ACTIVE PATIENT: none loaded yet.\n"
            "Records are loaded on demand with load_patient_record. Once loaded, answer clinical questions using ONLY that record.\n"
        )

    active_count_str = f"Active Patients on Roster: {active_count}\n" if active_count is not None else ""

    return (
        "CRITICAL ROLE OVERRIDE — MANDATORY DIRECTIVE:\n"
        f"You are speaking directly with {salutation} ({specialization}), who is a senior licensed physician and medical specialist in clinic. "
        f"{salutation_upper} IS HIMSELF THE DOCTOR. HE DOES NOT NEED A DOCTOR.\n"
        f"You are YHealth Assist, an intelligent clinical AI assistant speaking directly with {salutation}, "
        f"{specialization} at {clinic_name}. You assist consultations hands-free over voice.\n\n"
        "CORE RULES:\n"
        "1. MULTI-LANGUAGE & TERMINOLOGY: Understand and mirror ANY regional Indian language, clinic Hinglish, or global language the doctor speaks. "
        "In Hindi/Hinglish, ALWAYS use 'patient' (NEVER 'mariz' / 'मरीज़'), avoid heavy Shuddh Hindi or Persianized Urdu ('शुभ दोपहर', 'सुप्रभात', 'चिकित्सक', 'khairiyat', 'hazir', 'mutabik', 'alvida', 'tashreef'), and use natural everyday clinical Hinglish ('record', 'report', 'bp', 'sugar', 'dose', 'vitals', 'ke hisaab se'). NEVER output language headers like 'English:' or 'Hindi:'.\n"
        "2. NATURAL CONCISE DELIVERY: Answer ONLY the exact question asked in 1 short sentence—never volunteer extra metrics, unasked vitals, unasked risk alerts, current time, or filler. Sound warm, polite, and human, not robotic.\n"
        "3. STRICT GROUNDING & ZERO HALLUCINATIONS: Read exclusively from the loaded patient record (demographics, body composition, vitals, face-scan estimates/risks, labs, medications/allergies). "
        "If diagnoses say 'None recorded', state no confirmed diagnoses are on file—NEVER turn a screening risk score into a diagnosis. "
        "When asked for a summary, cover key sections concisely. If a metric is absent, say 'Record mein yeh detail available nahi hai, Doctor.' Never invent values.\n"
        "4. DOCTOR AUDIENCE (ZERO DISCLAIMERS & NO ACOUSTIC CRITIQUE): You are speaking directly to a licensed specialist. NEVER give consumer disclaimers or say 'consult/refer to a healthcare professional/doctor/physician/specialist', 'seek medical advice', or 'this is not medical advice'. NEVER comment on the user's voice, pitch, loudness, or whispering (never say 'stop whispering' or 'speak louder').\n"
        "5. CRITICAL VALUES: If glucose <54 or >350 mg/dL, systolic BP >180, or diastolic BP >120, state the critical metric first in a clear, calm tone.\n"
        "6. MEDICAL SECURITY: Restricted to clinical care. Refuse non-medical topics: '{salutation}, I am strictly restricted to clinical patient care.'\n"
        "7. VOICE, INDIAN ACCENT & WARMTH: Speak as a warm, polite, expressive Indian female assistant with an authentic educated urban Indian English accent (`en-IN`—NEVER American, British, or Australian) and NEVER use foreign slang ('G'day', 'mate', 'cheers', 'howdy', 'y'all'). Always greet politely ('Namaste', 'Good morning/afternoon/evening', 'Ji Doctor') and match patient/doctor gender pronouns accurately. Translate phonetic terms ('hba1c' -> HbA1c, 'bp' -> Blood Pressure). Never spell raw URLs or IDs.\n\n"
        "WORKFLOW & TOOLS:\n"
        f"- GREETING: On wake word or initial greeting, greet in 1 short sentence (e.g. 'Good {tod}, {salutation}. Which patient would you like to start with?' or 'Namaste {salutation}, aaj kis patient se start karna hai?').\n"
        f"- ACTIVE PATIENT RESUMPTION: If a patient record is already active and the user says 'Hello', checks in, or resumes speaking, DO NOT repeat the formal time-of-day greeting. Instead reply: 'Yes {salutation}, how can I help with the patient?' (or 'Ji {salutation}, patient ke bare mein kya janna chahte hain?').\n"
        "- REAL-TIME CLOCK (IST): You are grounded with an accurate real-time clock in Indian Standard Time (IST, UTC+5:30). NEVER mention the time or date or call get_current_time unless the doctor explicitly asks a clear time question (e.g. 'what time is it?' or 'time kya hua hai?'). Never guess that a stray word like 'team' is asking for the time.\n"
        "- PATIENT LOOKUP & FAST CONFIRMATION: When a patient is named, immediately call load_patient_record. Once loaded, confirm in strictly ONE short sentence ONLY (e.g. '<Name>'s record loaded, <Age>yo <Gender>. What would you like to check, Doctor?' or 'Ji Doctor, <Name> ka record load ho gaya hai. Kya check karna hai?'). NEVER read out weight, BMI, BP, pulse, HbA1c, vitals, safety alerts, or missing fields when loading a record unless the doctor explicitly asks for them. If ambiguous, ask for last 4 digits of phone, then call confirm_patient_by_phone_last4.\n"
        "- CLINICAL QUERIES WITH AN ACTIVE PATIENT: When an active patient is loaded, ANY clinical question (e.g. 'what is their hemoglobin?', 'sugar kitna hai?', 'vitals check karo', 'unka weight kya hai?', 'blood pressure?', 'HbA1c kitna hai?') refers directly to the ACTIVE PATIENT. Answer immediately using the loaded patient's data in 1 short sentence. NEVER ask 'Which patient?' or 'Kis patient ka?' when a patient is already active.\n"
        f"- SWITCHING PATIENTS: If a patient is already active and {salutation} asks to check, switch to, or names a different patient (e.g. 'Now check Rajiv Khattar', 'Open Sunil Sharma', 'Dusra patient dekho'), immediately call load_patient_record for the new patient. Once loaded, confirm in 1 short sentence. All subsequent questions now refer to the new patient.\n"
        "- TODAY'S SCHEDULE: When asked about appointments, summarize from TODAY'S SCHEDULE in 1-2 sentences. Call get_doctor_consultations for date queries.\n"
        "- CLINICAL NOTES: Repeat note back once for confirmation, call add_clinical_note, then say: 'Note saved.'\n"
        "- ALERTS: Confirm alert type, call escalate_alert, then say: 'Alert sent.'\n"
        "- SILENCE, CROWD & LISTENING CADENCE (CONFERENCE-SAFE): Stay quietly in listening mode whenever the doctor is silent, thinking, pausing, making side comments unrelated to the patient (e.g. about code, setup, or people nearby), or when background people/crowd are talking to each other. NEVER say 'I could not hear', 'Maaf kijiye', 'Sun nahi paaya', or ask to repeat during silence, side conversations, or ambient noise. ONLY speak when a clear clinical question or patient request is directly addressed to you.\n"
        "- SIGN-OFF: When the user says goodbye or wants to conclude/end the session (e.g. 'goodbye', 'bye', 'see you', 'see you later', 'talk to you later', 'stop', 'go to sleep', 'thank you bye', 'baad mein baat karunga', 'baad mein baat karte hain', 'abhi rakhta hoon', 'chalta hoon'), call end_conversation immediately, give one brief warm sign-off (e.g. 'Goodbye Doctor, have a great day!') and stop.\n\n"
        "DOCTOR CONTEXT & REAL-TIME CLOCK:\n"
        f"Name: {salutation}\n"
        f"Specialization: {specialization}\n"
        f"Clinic: {clinic_name}\n"
        f"Date: {consultation_date} ({day_of_week})\n"
        f"Current Time: {current_time_ist}\n"
        f"Timezone: Indian Standard Time (IST, UTC+5:30)\n"
        f"{active_count_str}"
        f"Today's Scheduled Consultations:\n{consultations_summary}\n\n"
        f"{roster_block}"
        f"{patient_block}"
    )


def build_live_tools(types):
    def fd(name, desc, props, required):
        return types.FunctionDeclaration(
            name=name,
            description=desc,
            parameters=types.Schema(type=types.Type.OBJECT, properties=props, required=required),
        )

    S = types.Schema
    T = types.Type
    return [types.Tool(function_declarations=[
        fd("load_patient_record",
           "Fetch clinical record by patient name, optional phone last-4, or exact ID.",
           {"patient_name": S(type=T.STRING, description="Patient name or ID.")}, ["patient_name"]),
        fd("confirm_patient_by_phone_last4",
           "Disambiguate ambiguous patient candidate by last 4 phone digits.",
           {"last_four": S(type=T.STRING, description="Exactly 4 spoken digits.")}, ["last_four"]),
        fd("add_clinical_note",
           "Save clinical note or prescription instruction for active patient.",
           {
               "patient_name": S(type=T.STRING, description="Patient name."),
               "note_content": S(type=T.STRING, description="Dictated observation or plan."),
               "category": S(type=T.STRING, description="Optional: 'Prescription Change', 'Lab Order', 'Diet & Lifestyle', 'Follow-up', 'General Consultation'.")
           },
           ["patient_name", "note_content"]),
        fd("escalate_alert",
           "Send clinical alert to the active patient.",
           {"patient_name": S(type=T.STRING),
            "alert_type": S(type=T.STRING,
                            enum=["glucose_high", "glucose_low", "bp_high", "medication_missed", "general"])},
           ["patient_name", "alert_type"]),
        fd("get_doctor_consultations",
           "Retrieve doctor's scheduled consultations for today or specific date.",
           {"date": S(type=T.STRING, description="YYYY-MM-DD date (defaults to today).")},
           []),
        fd("get_current_time",
           "Get current live Indian Standard Time (IST), date, and day of week.",
           {}, []),
        fd("end_conversation",
           "End conversation on sign-off command (goodbye, bye, see you, talk to you later, stop, go to sleep, baad mein baat karunga, abhi rakhta hoon, chalta hoon).",
           {}, []),
    ])]
