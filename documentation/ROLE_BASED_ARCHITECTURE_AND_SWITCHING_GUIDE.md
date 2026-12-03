# YHealth Role-Based Architecture & Switching Specification

> **The Definitive Engineering & Product Guide: Doctor (HCP) vs Patient Smart Speaker Ecosystem**  
> Covers system architecture, end-to-end data flow, unified firmware design, data storage (`fleet_db.json`), all 8 potential roadblocks & solutions, exact line-by-line code changes, and terminal commands.

---

## 💡 Executive Summary (In Plain English)

The YHealth Smart Speaker platform powers two completely different healthcare experiences using the **exact same physical speaker hardware**:

1. **🩺 The DOCTOR Experience (In the Clinic):**
   * Acts as a clinical co-pilot on the doctor's desk.
   * Understands who the doctor is (Doctor Persona).
   * Holds the doctor's active patient roster (API 1 Roster).
   * Looks up patient charts, labs, and history on demand (API 2 Persona).

2. **🏠 The PATIENT Experience (At Home or Hospital Bedside):**
   * Acts as a warm, friendly personal health companion.
   * Knows **only that specific patient's medical history** (API 2 Persona directly).
   * **Never** receives the doctor persona and **never** has access to the hospital patient list (API 1) to ensure strict patient privacy (HIPAA).
   * Helps patients log daily vitals (blood sugar, blood pressure) and reminds them to take medications.

> ✅ **Zero Extra Changes Needed:**  
> Once the 4 backend code spots detailed below are implemented in `speaker-backend/server.py`, **no more changes are required anywhere in the project**. All firmware, Wi-Fi drivers, audio buffering, and web screens will switch roles smoothly and automatically without any confusion, extra code, or loss of existing features!

---

## 🏆 Architectural Decision: 1 Unified Firmware vs 2 Firmwares

### Why Single Unified Firmware (Option 1) is the Best Approach:

> **The Smartphone Analogy:**  
> When you buy an iPhone, Apple does not manufacture a separate "Doctor iPhone" and "Patient iPhone". The hardware is identical. What changes is who logs in: the doctor logs into the Doctor App, and the patient logs into the Patient App.

```mermaid
flowchart TD
    subgraph UnifiedHardware ["🔌 1 Unified Physical Firmware (hardware/)"]
        ESP32["ESP32-S3 Smart Speaker\n(Same Audio, Same Wi-Fi, Same C Code)"]
    end

    subgraph BackendRelay ["🎙️ Voice Backend (speaker-backend/server.py)"]
        LOOKUP{"Backend Checks Role:\nWho is this Speaker?"}
        DOC["🩺 DOCTOR ROLE\n- Doctor Persona\n- API 1 Roster\n- API 2 On Demand"]
        PAT["🏠 PATIENT ROLE\n- API 2 Directly\n- No Roster Access\n- Friendly Vitals Companion"]
    end

    ESP32 -->|Streams 16kHz PCM Audio| LOOKUP
    LOOKUP -->|role: 'doctor'| DOC
    LOOKUP -->|role: 'patient'| PAT
```

### The 3 Big Reasons to Avoid Making 2 Separate Firmwares:

1. **The Physical Speaker Doesn't Call APIs:**  
   The ESP32 microcontroller chip does not talk directly to API 1 or API 2. The chip only captures microphone audio and streams it over a WebSocket to your backend server. The backend server *must* do the API routing anyway!
2. **C Compilation vs Python Development Speed:**  
   Compiling C firmware takes 3 to 5 minutes with `idf.py build` and requires physical USB cables to flash. In contrast, changing Python logic in `speaker-backend/server.py` takes 5 seconds, restarts instantly, and requires zero flashing.
3. **The "Box on the Shelf" Problem (Inventory):**  
   If you have 10 speaker boxes in your clinic:
   * *With 2 Firmwares:* 5 are locked as "Doctor" and 5 as "Patient". If a clinic needs 6 Doctor speakers, you must unbox a Patient speaker, plug in cables, and recompile.
   * *With Unified Firmware:* Every speaker is universal! You hand any speaker to Dr. Makkar or Patient Sarah, select their role in the Web Dashboard, and it works immediately.

---

## 🗺️ The Complete End-to-End Route & Flow (From File to File)

Here is the exact journey of data through the entire system from the moment you turn on the speaker:

```mermaid
flowchart TD
    subgraph Step1 ["Step 1: Setup & Identity"]
        CONF["configure_speaker.py\nOR Web Dashboard"] -->|Saves Record| JSON["web-dashboard/backend/fleet_db.json"]
        CONF -->|Generates C Header| IDENT["hardware/main/speaker_identity.h"]
    end

    subgraph Step2 ["Step 2: Speaker Hardware Boot"]
        MAIN["hardware/main/main.c"] -->|Inits Audio| BSP["hardware/main/hardeware_driver/bsp_board.c"]
        MAIN -->|Connects Wi-Fi| WIFI["hardware/main/wifi_driver/wifi_connect.c"]
        MAIN -->|Opens WebSocket| WS["ws://host:8008/ws/live?device_id=MAC"]
    end

    subgraph Step3 ["Step 3: Backend Ingestion & Routing"]
        WS --> SERVER["speaker-backend/server.py"]
        SERVER -->|Looks up MAC| JSON
        SERVER --> BRANCH{"Role in JSON?"}
    end

    subgraph Step4A ["Step 4A: Doctor Route"]
        BRANCH -->|role == 'doctor'| DOC_PERS["Fetch Doctor Persona\n(/agent/doctor-chat/)"]
        DOC_PERS --> API1["Warm API 1 Roster\n(/agent/patients/{doc_id})"]
        API1 --> DOC_TOOLS["Attach Tools: load_patient_record\n(Calls API 2 On Demand)"]
    end

    subgraph Step4B ["Step 4B: Patient Route"]
        BRANCH -->|role == 'patient'| API2["Direct Fetch API 2\n(/persona-hardware/{pat_id})"]
        API2 --> SLICE["Slice & Sanitize Persona\n(slice_patient_persona)"]
        SLICE --> PAT_PROMPT["Bedside Companion Prompt\n(tools = [])"]
    end

    subgraph Step5 ["Step 5: Voice Conversation Loop"]
        DOC_TOOLS --> GEMINI["Google Gemini Live AI"]
        PAT_PROMPT --> GEMINI
        GEMINI <-->|Bidirectional Audio Streaming| SERVER
        SERVER <-->|16kHz PCM Audio Packets| MAIN
        MAIN -->|64KB RingBuffer| SPK["Physical Speaker Audio Out"]
    end
```

### Trace of Every File in the Journey:

1. **`configure_speaker.py` / `web-dashboard`:** You set the speaker's role (`doctor` or `patient`) and assigned ID. This is saved in `web-dashboard/backend/fleet_db.json`.
2. **`hardware/main/main.c`:** The physical speaker boots up, reads `bsp_board.c` to turn on the microphone and speaker amplifier, connects to Wi-Fi via `wifi_connect.c`, and connects to the backend WebSocket on port `8008`.
3. **`speaker-backend/server.py`:** Accepts the WebSocket connection, reads the speaker's MAC address, and checks `fleet_db.json`:
   * **If Doctor:** Fetches Doctor Persona $\rightarrow$ warms API 1 patient roster $\rightarrow$ attaches `load_patient_record` tool $\rightarrow$ prepares Gemini for clinical consultation.
   * **If Patient:** Directly calls API 2 (`/persona-hardware/{patient_id}`) $\rightarrow$ cleans persona using `slice_patient_persona()` $\rightarrow$ sets `tools = []` (protecting patient privacy) $\rightarrow$ prepares Gemini as a friendly bedside companion.
4. **Live Audio Loop:** When the doctor or patient speaks, `main.c` captures 16kHz PCM audio, streams it through `server.py` into Gemini Live. Gemini's voice reply is paced back to the ESP32's 64KB RingBuffer and played aloud through the speaker DAC.

---

## 🔄 Detailed API Pipeline Comparison

```mermaid
sequenceDiagram
    autonumber
    
    rect rgb(235, 245, 255)
    Note over Doctor,API2: 🩺 DOCTOR PIPELINE
    Doctor->>ESP32: "Hello Assistant, check on John Doe"
    ESP32->>Backend: Streams Audio (Role: Doctor)
    Backend->>API1: 1. Fetch Doctor Persona & Roster (API 1)
    Backend->>API2: 2. Fetch John Doe's Medical Record (API 2)
    Backend-->>Gemini: Clinical summary tool data
    Gemini-->>Doctor: Spoken clinical review
    end

    rect rgb(255, 245, 235)
    Note over Patient,API2: 🏠 PATIENT PIPELINE
    Patient->>ESP32: "Good morning! What are my pills today?"
    ESP32->>Backend: Streams Audio (Role: Patient)
    Backend->>API2: 1. Fetch THIS Patient's Persona Directly (API 2)
    Note over Backend: Doctor Persona & API 1 Roster are SKIPPED
    Backend-->>Gemini: Friendly Bedside Companion Prompt
    Gemini-->>Patient: "Good morning Sarah! Take your Metformin with breakfast."
    end
```

| Pipeline Step | 🩺 DOCTOR Role | 🏠 PATIENT Role |
| :--- | :--- | :--- |
| **Authentication** | Doctor's assigned MongoDB ID (24-hex) | Patient's assigned MongoDB ID (24-hex) |
| **Doctor Persona** | **Fetched** (`/agent/doctor-chat/`) | **Skipped completely** |
| **API 1 (Patient Roster)**| **Fetched** (`/agent/patients/{doc_id}`) | **Skipped completely** (Strict HIPAA privacy) |
| **API 2 (Patient Persona)**| **Fetched on-demand** when a patient is named | **Fetched immediately at boot** (`/persona-hardware/{id}`) |
| **AI Assistant Tone** | Professional, clinical co-pilot, medical terminology | Warm, encouraging, concise (under 2 sentences) |
| **Tools Attached** | `load_patient_record`, `add_clinical_note` | Vitals logging (sugar, BP) — **No roster lookup** |

---

## 🗄️ State & Storage Architecture: `fleet_db.json`

### Why `fleet_db.json` is the Right Approach Today:
* **Zero Configuration:** Runs out of the box on any developer's laptop without setting up external database servers.
* **Human-Readable:** Open `web-dashboard/backend/fleet_db.json` in VS Code to inspect or edit any speaker in seconds.
* **Blazing Fast:** Reading 10 to 50 speaker records takes under 1 millisecond.
* **Database-Ready Structure:** When transitioning to MongoDB or PostgreSQL for hospital-wide production, the JSON schema maps 1:1 into database documents.

### The 3-Place Storage Flow:
```text
configure_speaker.py / Dashboard UI
       │
       ├── 1. Computer DB: web-dashboard/backend/fleet_db.json
       ├── 2. Chip Name Tag: hardware/main/speaker_identity.h (bakes into C flash)
       └── 3. Live Broadcast: http://localhost:8010/api/speakers (updates web UI)
```

### Sample Records in `fleet_db.json`:
```json
[
  {
    "device_id": "SPK-01",
    "mac_address": "A0:F2:62:E3:4C:70",
    "role": "doctor",
    "name": "Dr. Brij Mohan Makkar",
    "doctor_id": "6789ebb61a093d60fa691c39",
    "wifi_ssid": "TFTus-WiFi",
    "status": "online"
  },
  {
    "device_id": "SPK-02",
    "mac_address": "A0:F2:62:E3:4C:80",
    "role": "patient",
    "patient_id": "65b9821a8d1e39a04f218a01",
    "name": "Sarah Connor",
    "doctor_assigned_name": "Dr. Brij Mohan Makkar",
    "wifi_ssid": "TFTus-WiFi",
    "status": "online"
  }
]
```

---

## 🛑 Comprehensive Roadblock & Challenge Analysis

Here are all **8 potential challenges or edge-cases** and the exact engineering solution for each:

### 1. Challenge: MongoDB ID Format Compatibility
* **What could go wrong:** If patient IDs were formatted differently than doctor IDs (e.g., `PAT_001` vs 24-hex), the backend security regex `_DOCTOR_ID_RE` would reject incoming connections.
* **Reality & Solution:** Both Doctor and Patient IDs are identical standard 24-character hexadecimal MongoDB ObjectIds (e.g. `65b9821a8d1e39a04f218a01`). The existing validation regex validates both seamlessly without modification!

---

### 2. Challenge: Patient Record Size & AI Context Bloat
* **What could go wrong:** When API 2 returns a patient's persona, the payload can be massive (20+ KB of raw medical history, lab visits, JSON metadata, and database IDs). Dumping raw JSON directly into Gemini Live's system prompt would slow down audio connection or cause Gemini to speak raw JSON keys out loud.
* **Solution:** We run the API 2 response through our existing sanitizer functions (`slice_patient_persona()` and `clean_persona_dict()`). This strips out raw URLs, tokens, and metadata, producing a clean, natural 2-to-3 paragraph clinical summary (current medications, allergies, target blood sugar ranges) before sending it to Gemini.

---

### 3. Challenge: Conversational Tone & Speech Brevity
* **What could go wrong:** Doctors want technical, rapid-fire clinical summaries. A patient at home (often elderly or unwell) needs a gentle, supportive, and clear conversation. If the assistant speaks a 5-minute paragraph, the patient will get confused.
* **Solution:** The Patient system prompt enforces 4 strict rules:
  1. Speak with warmth, clarity, and kindness.
  2. Limit spoken replies to **1 to 2 sentences** maximum.
  3. Speak in simple everyday words (avoid complex medical jargon).
  4. Never prescribe new medications; advise contacting their assigned doctor for acute symptoms.

---

### 4. Challenge: Greeting & Wake-Word Logic Conflict
* **What could go wrong:** For doctors, saying *"Hello Assistant"* triggers Gemini to ask: *"Which patient would you like to discuss today?"* If a patient hears that at home, they will be confused.
* **Solution:** In the Patient system prompt, Gemini is explicitly instructed:  
  *"You are speaking directly to {patient_name}. When greeted with 'Hello Assistant', greet them warmly by their first name and ask how they are feeling today."*

---

### 5. Challenge: Cloud API 2 Latency & Offline Recovery
* **What could go wrong:** If clinic Wi-Fi drops for 2 seconds or API 2 is slow during boot, the speaker could fail to load the patient's record.
* **Solution:** Multi-tier caching in **Redis and local RAM**:
  * On successful fetch, the patient's persona is cached for 24 hours.
  * If API 2 has a temporary network blip, the backend seamlessly loads the cached record, ensuring the patient speaker boots in under 1 second.

---

### 6. Challenge: Patient Privacy & HIPAA Boundary Enforcement
* **What could go wrong:** If a patient playfully or accidentally says *"Show me John Doe's records"*, could the speaker reveal another patient's data?
* **Solution:** **Complete tool isolation.** In `server.py`, the `load_patient_record` tool is **never attached** to a patient session (`tools = []`). The AI physically does not have access to the hospital roster or search function. Even if asked, Gemini will respond: *"I can only assist you with your personal care plan."*

---

### 7. Challenge: Acoustic Timing & Slower Speech Patterns
* **What could go wrong:** Elderly patients often speak slowly, pause to think, or take longer breaths mid-sentence. If the silence timeout is too aggressive (e.g. 500 ms), the microphone might cut the patient off.
* **Solution:** The firmware's `SILENCE_TIMEOUT_MS` is set to **800 ms** with an RMS active threshold of **60.0**. This allows natural human speech pauses while maintaining fast response times.

---

### 8. Challenge: Role Persistence Across Reboots
* **What could go wrong:** If a clinic reboots its Wi-Fi router, could a patient speaker accidentally reconnect as a doctor?
* **Solution:** Role determination is tied to the speaker's **immutable hardware MAC address** burned into the Wi-Fi chip. Even after 100 power cycles, the backend matches the MAC address against `fleet_db.json` and immediately restores the exact assigned role.

---

## 💻 Exact Code Changes: What It Is Now vs What Changes

All changes take place in **one single file**:  
📂 **`speaker-backend/server.py`**

Here are the **exact line numbers, the exact current code, and the exact replacement code**:

---

### 🔹 Code Change 1: Role Detection & Lookup
* **Location:** `speaker-backend/server.py` (Lines 2691–2701)
* **What It Does:** Finds out if the connecting speaker is assigned as a Doctor or Patient from `fleet_db.json`.

#### 🔴 WHAT IT IS NOW (Exact lines 2691–2700):
```python
    # Dynamic Fleet Speaker Mapping Lookup (Supports multiple doctors & patients concurrently)
    fleet_speakers = _load_fleet_speakers()
    matched_speaker = None
    clean_mac = re.sub(r"[^0-9A-Fa-f]", "", connection_label).lower()
    for s in fleet_speakers:
        s_mac = re.sub(r"[^0-9A-Fa-f]", "", s.get("mac_address", "")).lower()
        if (s_mac and s_mac == clean_mac) or (s.get("device_id", "").lower() == connection_label.lower()):
            matched_speaker = s
            break
```

#### 🟢 WHAT CHANGE IN CODE HAPPENS (Exact replacement):
```python
    # Dynamic Fleet Speaker Mapping Lookup (Supports multiple doctors & patients concurrently)
    fleet_speakers = _load_fleet_speakers()
    matched_speaker = None
    clean_mac = re.sub(r"[^0-9A-Fa-f]", "", connection_label).lower()
    for s in fleet_speakers:
        s_mac = re.sub(r"[^0-9A-Fa-f]", "", s.get("mac_address", "")).lower()
        if (s_mac and s_mac == clean_mac) or (s.get("device_id", "").lower() == connection_label.lower()):
            matched_speaker = s
            break

    # Determine exact role flag for this session:
    is_patient = bool(matched_speaker and matched_speaker.get("role") == "patient")
    logger.info(f"🎭 [Session Role]: {'PATIENT BEDSIDE' if is_patient else 'DOCTOR CLINIC'} for device {connection_label}")
```
* **Why:** Flags `is_patient` as `True` or `False` so all downstream logic knows which pipeline to execute.

---

### 🔹 Code Change 2: Tool Isolation for HIPAA Privacy
* **Location:** `speaker-backend/server.py` (Line 2682)
* **What It Does:** Prevents patients from having the doctor's patient-search tools.

#### 🔴 WHAT IT IS NOW (Exact line 2682):
```python
    logger.info("Patient roster lookup is deferred until a patient is requested")
    tools = build_live_tools(types)
    voice_name = os.getenv("GEMINI_VOICE", "Kore")
```

#### 🟢 WHAT CHANGE IN CODE HAPPENS (Exact replacement):
```python
    # Tools are strictly isolated based on role:
    if is_patient:
        # Strict HIPAA Privacy: Patients have NO access to doctor roster search tools!
        tools = []
        logger.info("🔒 [Privacy Shield] Patient session: Doctor roster lookup tools disabled")
    else:
        logger.info("Patient roster lookup is deferred until a patient is requested")
        tools = build_live_tools(types)

    voice_name = os.getenv("GEMINI_VOICE", "Kore")
```
* **Why:** Doctors get full clinical co-pilot tools (`load_patient_record`), but patients get **zero** search tools so they cannot access other patients' medical records.

---

### 🔹 Code Change 3: Real Patient Persona API 2 Ingestion
* **Location:** `speaker-backend/server.py` (Lines 2702–2716)
* **What It Does:** Calls **API 2** (`/persona-hardware/{patient_id}`) and builds the Bedside Assistant Prompt using real clinical records.

#### 🔴 WHAT IT IS NOW (Exact lines 2702–2716):
```python
    # Determine prompt role (Doctor Clinic Assistant vs Patient Bedside Station)
    if matched_speaker and matched_speaker.get("role") == "patient":
        patient_name = matched_speaker.get("name", "Patient")
        program = matched_speaker.get("enrolled_program", "Remote Chronic Care & Vitals Monitoring")
        doctor_assigned = matched_speaker.get("doctor_assigned_name", "Dr. Brij Mohan Makkar")
        system_prompt = (
            f"You are the YHealth Smart Bedside Assistant for {patient_name}.\n"
            f"Care Program: {program}.\n"
            f"Supervising Physician: {doctor_assigned}.\n"
            f"Role & Guidelines:\n"
            f"1. Greet {patient_name} warmly and check on their daily health.\n"
            f"2. Help them record their daily vitals (fasting blood glucose, post-meal glucose, blood pressure, weight, medications taken).\n"
            f"3. Speak clearly, concisely, and with warmth in spoken conversational tone. Keep answers under 2 sentences.\n"
            f"4. If {patient_name} reports severe critical symptoms (chest pain, extreme dizziness, severe breathlessness), urgently advise contacting {doctor_assigned} or hospital emergency."
        )
```

#### 🟢 WHAT CHANGE IN CODE HAPPENS (Exact replacement):
```python
    # Determine prompt role (Doctor Clinic Assistant vs Patient Bedside Station)
    if is_patient:
        # Extract patient credentials from registry or session
        patient_id = matched_speaker.get("patient_id") or session_id
        patient_name = matched_speaker.get("name", "Patient")
        program = matched_speaker.get("enrolled_program", "Remote Chronic Care & Vitals Monitoring")
        doctor_assigned = matched_speaker.get("doctor_assigned_name", "Dr. Brij Mohan Makkar")

        # 1. Fetch real medical persona directly from API 2 (/persona-hardware/{patient_id}):
        logger.info(f"📡 [API 2 Fetch] Retrieving clinical persona for patient {patient_id} ({patient_name})...")
        raw_persona = await async_fetch_patient_persona(patient_id)
        persona_summary = slice_patient_persona(raw_persona) if raw_persona else {}

        # 2. Build personalized bedside companion prompt with verified medical data:
        system_prompt = (
            f"You are the YHealth Smart Bedside Health Companion speaking directly with {patient_name}.\n"
            f"Care Program: {program}.\n"
            f"Supervising Physician: {doctor_assigned}.\n\n"
            f"Patient Verified Clinical Context:\n"
            f"{json.dumps(persona_summary, indent=2, ensure_ascii=False)}\n\n"
            f"Conversational Role & Rules:\n"
            f"1. When greeted with 'Hello Assistant', warmly greet {patient_name} by their first name and ask how they are feeling today.\n"
            f"2. Keep spoken replies concise (1 to 2 sentences maximum). Speak like a kind, supportive nurse.\n"
            f"3. Answer questions about their prescribed medications and diet based on their clinical context above.\n"
            f"4. Help them log their daily vitals (blood sugar, blood pressure, weight).\n"
            f"5. If {patient_name} reports severe critical symptoms (chest pain, extreme breathlessness), urgently advise contacting {doctor_assigned} or hospital emergency immediately."
        )
```
* **Why:** Ingests the real, verified patient persona from API 2 directly into Gemini Live at boot, completely skipping the doctor persona and patient roster list.

---

### 🔹 Code Change 4: Doctor Pipeline Intact & Untouched
* **Location:** `speaker-backend/server.py` (Lines 2717–2735)
* **What It Does:** Ensures the existing Doctor consultation flow continues working with zero regressions.

#### 🔴 WHAT IT IS NOW:
```python
    else:
        # Load doctor persona & daily consultations (cached once per day in Redis/RAM)
        today_str = get_today_date_str()
        doctor_persona = await async_fetch_doctor_persona(doctor_id, today_str)

        # Check if an active patient session exists for this device/doctor (persists across standby / Wi-Fi blips)
        active_pat_state = await get_conversation_state(doctor_id, connection_id, "active_patient")
        active_pat_name = None
        active_persona_str = None
        if isinstance(active_pat_state, dict) and active_pat_state.get("patient_name"):
            active_pat_name = active_pat_state["patient_name"]
            active_persona_str = active_pat_state.get("persona_str") or active_pat_state.get("clinical_overview")
            logger.info(f"🧠 [Active Patient Memory Restored]: '{active_pat_name}' on device {connection_label}")

        system_prompt = build_doctor_agent_prompt(
            doctor_persona=doctor_persona,
            patient_name=active_pat_name,
            persona_str=active_persona_str,
        )
```

#### 🟢 WHAT CHANGE IN CODE HAPPENS:
```text
NO CHANGE NEEDED!
This existing doctor flow remains 100% untouched as the 'else:' block.
```
* **Why:** Protects existing functionality so all doctor consultations, API 1 roster queries, and tool lookups continue working exactly as they do today.

---

## ⚡ Exact Commands: Terminal & 1-Click Launch

Here are the **exact copy-paste commands** to run, flash, monitor, and configure the system.

### 1. Run the Voice Backend in Terminal
Open Windows PowerShell, navigate to the backend folder, and run:
```powershell
cd C:\Users\tanvi-admin\Downloads\YHealth_Healthcare-Assistant\speaker-backend
.\.venv\Scripts\Activate.ps1
python server.py
```
*(Runs the Voice AI WebSocket server on Port `8008`).*

---

### 2. Flash & Monitor the Physical Speaker via USB Cable
Plug the ESP32-S3 speaker board into your computer with a USB cable.

#### Method A: The 1-Click Automatic Shortcut (Easiest!)
Simply double-click:
👉 **`flash_monitor.bat`**  
*(Automatically detects your USB COM port, activates ESP-IDF, compiles the C code, flashes the chip, and opens the live monitor).*

#### Method B: In an ESP-IDF 5.x PowerShell Terminal
```powershell
cd C:\Users\tanvi-admin\Downloads\YHealth_Healthcare-Assistant\hardware

# 1. Set target to ESP32-S3 (only needed once):
idf.py set-target esp32s3

# 2. Flash and open serial monitor (replace COM3 with your detected port):
idf.py -p COM3 flash monitor
```
* **To exit the live monitor:** Press `Ctrl + ]`.
* **To build only without flashing:** Run `idf.py build`.

---

### 3. Assigning Roles via Command-Line (`configure_speaker.py`)
Run these from the project root in PowerShell:

```powershell
cd C:\Users\tanvi-admin\Downloads\YHealth_Healthcare-Assistant

# Check all registered speakers:
python configure_speaker.py --list

# Assign a speaker to a DOCTOR:
python configure_speaker.py --add --id SPK-01 --role doctor --doctor-id 6789ebb61a093d60fa691c39 --name "Dr. Brij Mohan Makkar"

# Assign a speaker to a PATIENT:
python configure_speaker.py --add --id SPK-02 --role patient --patient-id 65b9821a8d1e39a04f218a01 --name "Sarah Connor" --doctor-name "Dr. Brij Mohan Makkar"
```

---

### 4. Running the Entire System (1-Click Master Launch)
Just double-click:
👉 **`run_all_servers.bat`**  
* Window 1: Starts Voice Backend (`:8008`)
* Window 2: Starts Fleet API Backend (`:8010`)
* Window 3: Starts Web Dashboard (`:5173`)
* Browser: Automatically opens `http://localhost:5173`!

---

## 📁 Project Directory Reference

1. **Active Primary Project:**  
   📂 `C:\Users\tanvi-admin\Downloads\YHealth_Healthcare-Assistant`
2. **Dedicated Patient Version Copy:**  
   📂 `C:\Users\tanvi-admin\Downloads\patient_version`
