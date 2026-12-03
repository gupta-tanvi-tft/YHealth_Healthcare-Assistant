# Architecture and Data Flow

> **Official System Specification for YHealth Healthcare Assistant & Smart Speaker Fleet**  
> Describes the end-to-end data pipeline between the ESP32-S3 hardware (`hardware/main/main.c`), the Voice AI Backend (`speaker-backend/server.py`), and the Fleet Dashboard (`web-dashboard/`).

---

## 💡 Quick Overview (In Plain Words)

1. **Doctor talks to the speaker:** The microphone captures the doctor's voice.
2. **Audio is sent to the computer:** Over a fast, real-time connection (WebSocket), the audio travels to the Python Voice Backend.
3. **Voice Biometric Check:** The system verifies the doctor's voiceprint in real time so unauthorized voices cannot access private medical records.
4. **Gemini Live AI:** Google's Gemini AI understands the doctor's request (e.g. *"Look up patient Sarah Connor"*).
5. **Hospital API Search:** The backend queries the clinic database (API 1 & API 2) to safely retrieve Sarah Connor's verified medical history.
6. **Instant Spoken Reply:** The speaker plays back Gemini's answer naturally in under a second.
7. **Live Dashboard Update:** Clinic administrators and nurses see the speaker status and activity update in real-time on the hospital dashboard screen.

---

## 1. System Components & Responsibilities

| Component | Location in Code | Runs On | Main Responsibility |
| :--- | :--- | :--- | :--- |
| **ESP32-S3 Hardware** | `hardware/` | Waveshare ESP32-S3-AUDIO | Dual microphone sampling, local wake-word, LED status ring, speaker audio playback. |
| **Voice AI Backend** | `speaker-backend/` | PC / Server (Port `8008`) | WebSocket server, voice biometrics gatekeeper, Gemini Live bridge, clinic API 1 & 2 integration, and Redis caching. |
| **Fleet Backend API** | `web-dashboard/backend/` | PC / Server (Port `8010`) | Zero-Trust device authentication, room assignments, doctor fleet registry, and audit logging. |
| **Fleet Web Dashboard** | `web-dashboard/frontend/` | Web Browser (Port `5173`) | Modern React + Vite UI for clinic staff to monitor speaker health, Wi-Fi signal, and volume. |
| **Gemini Live AI** | Cloud Service | Google AI Datacenters | Listens to incoming 16kHz audio, runs conversational clinical reasoning, and streams back synthesized speech. |
| **Clinic API 1** | `https://ychat-be.yhealth.me` | Hospital Cloud | Provides the doctor's patient roster list. |
| **Clinic API 2** | `https://ychat-be.yhealth.me` | Hospital Cloud | Delivers the detailed medical persona/records for a selected patient. |
| **Redis Cache** | Memory Service | Local or Cloud | Caches patient rosters and short-lived conversation sessions to make lookups instantaneous. |

---

## 2. End-to-End System Architecture

```mermaid
flowchart TD
    subgraph Hardware ["🔌 Hardware Layer (ESP32-S3)"]
        MIC["ES7210 Mic Array\n(16kHz 16-bit Mono PCM)"]
        SPK["ES8311 DAC + Speaker\n(Audio Playback)"]
        RGB["WS2812 RGB LED Ring\n(Status Feedback)"]
    end

    subgraph VoiceRelay ["🎙️ Voice AI Backend (:8008)"]
        WS["Persistent WebSocket Gate\n(ws://localhost:8008/ws/live)"]
        VAD["Local Voice Activity Detector\n(Silence & Speech Segmentation)"]
        BIO["Voice Biometrics Gatekeeper\n(Checks Doctor Identity)"]
        GEMINI["Gemini Live Session\n(Bidirectional Audio AI)"]
        CACHE["Redis / RAM Cache\n(Rosters & Personas)"]
    end

    subgraph ClinicCloud ["🏥 Hospital Cloud APIs"]
        API1["API 1: Patient Roster\n(/agent/patients/{doctor_id})"]
        API2["API 2: Patient Persona\n(/persona-hardware/{patient_id})"]
    end

    subgraph FleetSystem ["💻 Fleet Dashboard (:8010 & :5173)"]
        FLEET_BE["Fleet API Server (:8010)"]
        DASHBOARD["React Web Dashboard (:5173)"]
    end

    MIC -->|Raw Audio Chunks| WS
    WS --> VAD
    VAD --> BIO
    BIO -->|Authorized Doctor| GEMINI
    BIO -->|Unauthorized| WS
    GEMINI <-->|Tool Calls & Medical Data| CACHE
    CACHE <--> API1
    CACHE <--> API2
    GEMINI -->|Synthesized Speech Audio| WS
    WS -->|Audio Packets| SPK
    WS -.->|Telemetry & Heartbeat| FLEET_BE
    FLEET_BE <--> DASHBOARD
```

---

## 3. Communication Protocols & Endpoints

| Connection | Protocol / Path | Purpose |
| :--- | :--- | :--- |
| **Device to Backend** | `ws://<backend-ip>:8008/ws/live/<doctor_id>` | Continuous two-way audio stream between ESP32 and Voice Backend. |
| **Backend to API 1** | `GET https://ychat-be.yhealth.me/agent/patients/{doctor_id}` | Retrieves the complete patient roster for the assigned doctor. |
| **Backend to API 2** | `GET https://ychat-be.yhealth.me/persona-hardware/{patient_id}` | Authenticated request using `x-hardware-token` to fetch the medical record. |
| **Backend to Gemini** | WebSockets (Bidi-streaming) | Real-time audio input and speech output with Google Gemini Live. |
| **Fleet Dashboard** | `http://localhost:5173` | Clinic interface communicating with Fleet Backend on `http://localhost:8010/api`. |

---

## 4. How the Patient Lookup Works

```mermaid
sequenceDiagram
    autonumber
    actor Doctor
    participant ESP32 as ESP32 Speaker
    participant Backend as Voice Backend (:8008)
    participant Gemini as Gemini Live AI
    participant API as Clinic APIs (1 & 2)

    Doctor->>ESP32: "Hello Assistant, check on John Doe"
    ESP32->>Backend: Streams 16kHz PCM audio
    Backend->>Backend: Biometric voice match verified (Score >= 0.65)
    Backend->>Gemini: Stream audio
    Gemini->>Backend: Tool Call: load_patient_record("John Doe")
    Backend->>API: Look up "John Doe" in Doctor's Roster (API 1)
    
    alt Single Match Found
        Backend->>API: Fetch Medical Details for Patient ID (API 2)
        API-->>Backend: Returns sanitized medical record
        Backend-->>Gemini: Returns record to AI
        Gemini-->>Backend: Streams spoken medical summary
        Backend-->>ESP32: Sends 16kHz audio chunks
        ESP32-->>Doctor: Plays answer through speaker
    else Multiple Patients with Same Name
        Backend-->>Gemini: Return: "Duplicate found, ask last 4 phone digits"
        Gemini-->>Doctor: "There are two John Does. What are the last 4 phone digits?"
        Doctor->>ESP32: "1234"
        ESP32->>Backend: Matches digits against candidate rows
        Backend->>API: Fetches validated persona
    end
```

---

## 5. Redis Caching & Memory Architecture

Redis keeps clinical interactions lightning-fast while protecting backend servers:

| Cache Item | Redis Key Format | Lifetime (TTL) | Everyday Purpose |
| :--- | :--- | :--- | :--- |
| **Doctor Roster** | `yhealth-assistant:roster:{doctor_id}` | 24 Hours | Complete list of patients assigned to the doctor. |
| **Patient Persona** | `yhealth-assistant:persona:{patient_id}` | 5 Minutes | Fresh clinical history and vital signs. |
| **Duplicate Choice** | `yhealth-assistant:pending:{conn_id}` | 3 Minutes | Remembers the candidate patients while asking for the phone digits. |
| **Active Session** | `yhealth-assistant:session:{conn_id}` | 30 Minutes | Remembers which patient is currently being discussed in the conversation. |

> ℹ️ **Offline Fallback:** If Redis is ever unavailable or turned off, the backend automatically falls back to internal RAM memory, ensuring the system keeps working smoothly.

---

## 6. Configuration Settings (`speaker-backend/.env`)

To set up the system, copy `speaker-backend/.env.example` to `speaker-backend/.env` and configure:

```ini
# Required: Google Gemini AI API Key
GEMINI_API_KEY=AIzaSy...

# Voice Engine Settings
GEMINI_LIVE_MODEL=gemini-3.1-flash-live-preview
GEMINI_VOICE=Kore
PORT=8008

# Clinic Cloud API Endpoints
PATIENTS_API_BASE_URL=https://ychat-be.yhealth.me/agent/patients
PATIENTS_API_DOCTOR_ID=YOUR_DOCTOR_ID
DEFAULT_DOCTOR_ID=YOUR_DOCTOR_ID
PERSONA_API_BASE_URL=https://ychat-be.yhealth.me/persona-hardware
PERSONA_HARDWARE_TOKEN=YOUR_HARDWARE_TOKEN

# Audio Buffering & Volume Tuning
GEMINI_IN_GAIN=1.4
GEMINI_OUT_GAIN=0.46
PLAYBACK_TARGET_LEAD_S=0.6
PLAYBACK_MAX_LEAD_S=1.0
```

---

## 7. How to Launch & Test

### The Easiest Way (1-Click)
Double-click:
👉 **`run_all_servers.bat`**  
*(This opens the Voice Backend, Fleet API, Web Dashboard, and launches your browser automatically).*

### Step-by-Step Manual Commands

#### 1. Voice Backend (`speaker-backend`):
```powershell
cd speaker-backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python server.py
```

#### 2. Fleet Dashboard (`web-dashboard`):
```powershell
# In one terminal:
cd web-dashboard\backend
pip install -r requirements.txt
python app.py

# In a second terminal:
cd web-dashboard\frontend
npm install
npm run dev
```

#### 3. Upload Code to ESP32 Speaker (`hardware`):
Connect the speaker with a USB cable:
```powershell
.\flash_monitor.bat
```
*(Or use `cd hardware && idf.py -p COM3 flash monitor`).*

---

## 8. Troubleshooting Common Issues

| Symptom | What it means | Simple Fix |
| :--- | :--- | :--- |
| **Speaker can't connect to backend** | Wrong computer IP, firewall blocking, or server not started. | Make sure `python server.py` is running. Check your PC's IP address with `ipconfig` and ensure port `8008` is allowed in Windows Firewall. |
| **Port 8008 already in use** | An old copy of the server is still running in the background. | Run `run_backend.bat` — it automatically detects and cleans up old stuck processes on port 8008. |
| **"We are updating the system" voice message** | Gemini AI quota or rate limit reached. | Check your Gemini API billing/quota in Google AI Studio. |
| **"Restarting system" voice message** | Network hiccup caused Gemini session to restart. | The system recovers automatically in a few seconds. |
| **Audio stutters or clips** | Wi-Fi signal drop or network jitter. | Move the speaker closer to the Wi-Fi router or increase `PLAYBACK_TARGET_LEAD_S` in `.env`. |
| **Patient not found** | Name spoken differs from roster spelling. | Ensure the spoken name matches the spelling in the clinic database. |

---

## 9. Clean Repository Structure

```text
YHealth_Healthcare-Assistant/
├── hardware/                  # ESP32-S3 firmware, audio drivers, and board code
├── speaker-backend/           # FastAPI Voice AI server (:8008) and Gemini relay
├── web-dashboard/             # Hospital fleet portal (Frontend :5173 + Backend :8010)
├── config/                    # Hardware MAC mapping and fleet room registries
├── scripts/                   # Provisioning, pairing, QR codes, and check_system.py
├── documentation/             # All system guides, architectures, and reports
├── run_all_servers.bat        # 1-Click Master launcher for all 3 servers
├── start_dashboard.bat        # 1-Click launcher for web dashboard only
├── run_backend.bat            # 1-Click launcher for voice backend only
└── flash_monitor.bat          # 1-Click USB firmware installer
```
