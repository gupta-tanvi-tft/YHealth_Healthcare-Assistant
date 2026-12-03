# YHealth Healthcare Assistant — Architecture & Technical Specifications

> **Complete System Specification for the YHealth Smart Speaker Fleet**  
> Covers embedded hardware (`hardware/`), real-time voice biometrics (`speaker-backend/`), zero-trust fleet management (`web-dashboard/`), and the client dashboard.

---

## 🌟 Executive Summary (In Plain English)

The YHealth Smart Speaker is an intelligent clinical assistant designed for hospitals and doctor's offices:
* **For Doctors:** It acts as a hands-free voice assistant. When a doctor says *"Hello Assistant, pull up patient records"*, it instantly verifies that it is indeed the doctor speaking (using voice biometrics), fetches the patient's medical details, and summarizes them out loud.
* **For Hospital IT Staff:** A web dashboard displays the health, signal strength, room assignment, and online/offline status of every speaker in the clinic.
* **For Patient Privacy (HIPAA):** If an unauthorized person (like a visitor) speaks into the microphone, the speaker will politely decline and keep all medical data private.

---

## 1. High-Level System Architecture

```mermaid
flowchart TD
    subgraph Hardware ["🔌 Hardware Layer (hardware/)"]
        MIC["ES7210 / ES7243 Mic Array\n(16kHz 16-bit Mono PCM)"]
        SPK["ES8311 / MAX98357A Speaker\n(Audio Playback)"]
        RGB["WS2812 RGB LED Status Ring"]
        WIFI["Wi-Fi STA Mode\n(DHCP / RSSI Monitoring)"]
        USB["USB CDC Serial\n(WebSerial NVS Provisioning)"]
    end

    subgraph EdgeBackend ["🎙️ Voice AI Backend (speaker-backend/ :8008)"]
        WS_GATE["Persistent WebSocket Server\n(Full-Duplex Audio Bus)"]
        VAD["Local Voice Activity Detector\n(Speech & Silence Segmentation)"]
        BIO["Acoustic Voice Biometric Gatekeeper\n(Voiceprint & Pitch Verification)"]
        GEMINI["Gemini 3.1 Flash Live Session\n(Bidirectional Bidi-Streaming)"]
    end

    subgraph FleetManagement ["💻 Fleet Ecosystem (web-dashboard/backend/ :8010)"]
        REST_API["Fleet REST & WebSocket API\n(/api/speakers, /status, /heartbeat)"]
        POSTGRES["Fleet Storage & Caching\n(Devices, Doctors, Audit Logs)"]
        BROADCAST["Real-time WebSocket Broadcast Manager"]
    end

    subgraph Client ["🖥️ Web Presentation (web-dashboard/frontend/ :5173)"]
        DASHBOARD["React + Vite Fleet Dashboard\n(Live Status, Modes, Telemetry)"]
    end

    MIC -->|Raw Audio Stream| WS_GATE
    WS_GATE --> VAD
    VAD --> BIO
    BIO -->|Authorized Doctor (Score >= 0.65)| GEMINI
    BIO -->|Blocked (Score < 0.65)| WS_GATE
    GEMINI -->|Synthesized Speech Audio| SPK
    WS_GATE -->|Mode Sync & Heartbeat| REST_API
    REST_API <--> POSTGRES
    REST_API -->|Live Events| BROADCAST
    BROADCAST --> DASHBOARD
    USB <-->|USB Serial 115200 Baud| DASHBOARD
```

---

## 2. Core Technology Stack

| Domain | Technology / Component | Everyday Role |
| :--- | :--- | :--- |
| **Embedded Hardware** | ESP32-S3 (Xtensa Dual-Core 240MHz, 8MB PSRAM) | Records audio from room microphones, plays sound to speaker, and drives the colored LED ring. |
| **Firmware SDK** | ESP-IDF v5.x (FreeRTOS, C99) in `hardware/` | Low-latency audio processing, Wi-Fi reconnection, and WebSocket streaming. |
| **Voice AI Backend** | Python 3.11, FastAPI, Uvicorn in `speaker-backend/` | Receives live audio from speakers, verifies doctor voices, and communicates with Gemini Live. |
| **Biometrics & DSP** | NumPy, SciPy (Signal & FFT), Librosa algorithms | Analyzes vocal tract resonance and natural pitch to authenticate the speaker in under 50 milliseconds. |
| **AI LLM Engine** | Google Gemini 3.1 Flash Live (bidi-streaming) | Clinical assistant that listens, reasons through medical questions, and speaks natural responses. |
| **Fleet Management** | FastAPI (Port `8010`) in `web-dashboard/backend/` | Manages speaker list, doctor room assignments, heartbeat tracking, and security audit logs. |
| **Web Dashboard** | React 18, Vite, Tailwind CSS in `web-dashboard/frontend/` | Beautiful clinic admin portal for monitoring speaker health, Wi-Fi signal, and volume. |

---

## 3. Real-Time Voice Biometrics (The Gatekeeper)

To comply with strict healthcare privacy standards (HIPAA), patient records are **never** disclosed to unrecognized voices. Every utterance through the speaker is verified before reaching the AI.

### How it Works (In Simple Words):
Just like a fingerprint, everyone's voice has two unique physical traits:
1. **Vocal Tract Shape:** The physical dimensions of your throat and mouth (captured as 64 mathematical measurements called MFCCs).
2. **Fundamental Pitch ($F_0$):** The natural highness or lowness of your vocal cords.

### The Verification Formula:
The system compares the spoken voice to the doctor's enrolled voiceprint:

$$\text{Match Score} = 
\begin{cases} 
0.75 \cdot \text{Vocal Tract Match} + 0.25 \cdot \text{Pitch Match} & \text{if Vocal Tract} \ge 0.85 \\
0.60 \cdot \text{Vocal Tract Match} + 0.40 \cdot \text{Pitch Match} & \text{if Pitch} \ge 0.25 \\
0.45 \cdot \text{Vocal Tract Match} + 0.55 \cdot \text{Pitch Match} & \text{otherwise}
\end{cases}$$

* **Passing Score:** $\text{Score} \ge 0.65$ unlocks access.
* **Instant:** Takes less than 50 milliseconds.
* **Zero First-Word Loss:** While verifying, the speaker's first greeting words (e.g. *"Hello"*) are held in a tiny memory buffer so they aren't lost once authorized.

---

## 4. Speaker Operating Modes & Life Cycle

Every speaker in the hospital operates in one of three clean states:

```mermaid
stateDiagram-v2
    [*] --> OFFLINE: Speaker Powered Off / Disconnected
    OFFLINE --> STANDBY: Wi-Fi Connected & IP Bound
    STANDBY --> ONLINE: "Hello Assistant" / Doctor Speaks
    ONLINE --> STANDBY: 2 Minutes Inactivity / Doctor Says "Goodbye"
    STANDBY --> OFFLINE: Wi-Fi Lost / Power Off
    ONLINE --> OFFLINE: Sudden Network Loss
```

### The 3 Modes at a Glance:

| Mode | Wi-Fi | Voice Server | Gemini AI Status | What the Speaker is Doing |
| :--- | :--- | :--- | :--- | :--- |
| 🟢 **ONLINE** | Connected | Active | Active Live Session | Actively conversing with doctor, streaming audio, and looking up records. |
| 🟡 **STANDBY** | Connected | Paused | Suspended (**0 Token Cost**) | Quietly waiting for the doctor to say "Hello Assistant". Conserves power and AI quota. |
| 🔴 **OFFLINE** | Disconnected | Closed | Terminated | Powered off or out of Wi-Fi range. Dashboard alerts IT staff. |

---

## 5. Security & Hardware Safeguards

1. **Acoustic Feedback Shield:**
   * When an unauthorized voice is blocked, the speaker gives a polite rejection notice.
   * A 6-second rate limiter ensures the speaker's own voice cannot accidentally trigger the microphone in a loop.
2. **1-Click Web-Serial Wi-Fi Setup:**
   * Doctors or IT staff can plug a new speaker into their laptop with a USB cable and configure clinic Wi-Fi with one click from the web dashboard.
   * Credentials are sent securely to the ESP32's encrypted internal memory (NVS) using:
     ```text
     SET_WIFI:<ssid>:<password>\n
     ```
3. **Audit Logging:**
   * Every access attempt, whether authorized or blocked, is logged with timestamp, speaker ID, and confidence score for clinic compliance audits.
