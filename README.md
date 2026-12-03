# YHealth Healthcare Assistant & Smart Speaker Fleet

> **An Intelligent Voice Assistant & Fleet Management Ecosystem for Clinical Environments**  
> Combines embedded IoT audio hardware (ESP32-S3), real-time Voice AI (Google Gemini Live), acoustic voice biometrics, and a full-stack hospital fleet dashboard.

---

## 🌟 At a Glance (In Simple Words)

1. 🎙️ **The Doctor Speaks:** A doctor walks up to the smart speaker and says, *"Hello Assistant, show me John Doe's records."*
2. 🔒 **Voice Biometric Gatekeeper:** The system checks the doctor's unique voiceprint in real time. If an unauthorized person speaks, patient medical records are kept completely secure.
3. 🧠 **AI Brain (Gemini Live):** If authorized, Google's Gemini Live AI analyzes the speech and fetches patient information from the hospital clinic database.
4. 🔊 **Spoken Answer:** The speaker answers in a natural, friendly voice in less than one second, while the hospital dashboard updates live on clinic screens.

---

## ⚡ Super Easy 1-Click Launch

You **never** need to open multiple command prompts or type long terminal commands to test the system!

Just open this folder and **double-click**:
👉 **`run_all_servers.bat`**

### What happens automatically:
* 🟢 **Window 1:** Starts the **Voice AI Brain** (`speaker-backend` on port `8008`).
* 🟢 **Window 2:** Starts the **Clinic & Fleet API** (`web-dashboard/backend` on port `8010`).
* 🟢 **Window 3:** Starts the **Hospital Web Dashboard** (`web-dashboard/frontend` on port `5173`).
* 🌐 **Browser:** Automatically opens `http://localhost:5173` so you can view and use the dashboard immediately!

---

## 📁 Clean Project Structure

```
YHealth_Healthcare-Assistant/
├── hardware/                  # 🔌 ESP32-S3 Embedded C Firmware & Audio Drivers
│   ├── main/                  # Core firmware (main.c, bsp_board, rgb_led, wifi)
│   ├── CMakeLists.txt         # ESP-IDF build system
│   ├── flash_monitor.bat      # 1-Click tool to upload code to the speaker via USB
│   └── platformio.ini         # Alternative PlatformIO build configuration
│
├── speaker-backend/           # 🎙️ FastAPI Voice AI Relay Server (Port 8008)
│   ├── server.py              # Main voice WebSocket server & Gemini Live bridge
│   ├── .env.example           # Example environment variables (API keys, ports)
│   ├── requirements.txt       # Python dependencies (fastapi, google-genai, etc.)
│   └── Dockerfile             # Production container definition
│
├── web-dashboard/             # 💻 Hospital Fleet Management Dashboard
│   ├── backend/               # Fleet API & Zero-Trust Auth Server (Port 8010)
│   └── frontend/              # Modern React + Vite + Tailwind Web UI (Port 5173)
│
├── config/                    # ⚙️ Official Configuration Files
│   ├── speaker_device_mapping.json  # Links hardware MAC addresses to Doctors
│   └── speaker_fleet_registry.json  # Clinic fleet registry and room assignments
│
├── scripts/                   # 🛠️ Official Management & Provisioning Tools
│   ├── check_system.py        # System health diagnostics (tests all services)
│   ├── configure_speaker.py   # Interactive tool to view and change speaker settings
│   ├── generate_speaker_qrs.py # Generates printable QR codes for each speaker
│   ├── pair_speaker_wifi.py   # Sends clinic Wi-Fi credentials to speaker over USB
│   └── run_dual_speakers.bat  # Monitors 2 hardware boards at the same time
│
├── documentation/             # 📚 Comprehensive Guides & Specifications
│   ├── ARCHITECTURE_AND_DATA_FLOW.md # Complete system pipeline & API details
│   ├── PROJECT_SYSTEM_ARCHITECTURE_DOCUMENTATION.md # Full technical specification
│   ├── MODES_UPDATE_STEP_BY_STEP_GUIDE.md # Online, Standby, and Offline states
│   ├── KVM2_DEPLOYMENT_GUIDE.md       # Linux VPS / Cloud Docker deployment
│   ├── SYSTEM_OPTIMIZATION_AND_FIXES_SUMMARY.md # Hardware & buffer tuning history
│   └── voice_jitter_technical_details.md # Low-latency audio engineering guide
│
├── run_all_servers.bat        # 🚀 1-Click: Starts all 3 servers + opens browser
├── start_dashboard.bat        # 💻 1-Click: Starts only the web dashboard
├── run_backend.bat            # 🎙️ 1-Click: Starts only the voice backend
└── flash_monitor.bat          # 🔌 1-Click: Flashes firmware to USB speaker
```

---

## 🌐 Ports & Services Summary

| Service | Port | What it does | Default Address |
| :--- | :--- | :--- | :--- |
| **Voice AI Backend** | `8008` | Handles live audio streaming & Gemini AI | `http://localhost:8008` (WebSocket: `ws://localhost:8008/ws/live/<doctor_id>`) |
| **Fleet API Backend** | `8010` | Manages speaker list, doctor rooms, & logs | `http://localhost:8010` |
| **Web Dashboard UI** | `5173` | Interactive clinic website for doctors & staff | `http://localhost:5173` |

---

## 🛠️ Manual Setup & Development

If you prefer to run services individually from the command line:

### 1. Voice AI Backend (`speaker-backend`)
```powershell
cd speaker-backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env    # Configure your GEMINI_API_KEY inside .env
python server.py
```

### 2. Fleet Web Dashboard (`web-dashboard`)
```powershell
# In Terminal 1 - Backend API:
cd web-dashboard\backend
pip install -r requirements.txt
python app.py

# In Terminal 2 - Frontend UI:
cd web-dashboard\frontend
npm install
npm run dev
```

### 3. ESP32-S3 Hardware Firmware (`hardware`)
Plug your ESP32-S3 board in via USB, open an ESP-IDF 5.x terminal:
```powershell
cd hardware
idf.py set-target esp32s3
idf.py menuconfig              # Set your clinic Wi-Fi & backend server IP
idf.py flash monitor
```
*(Or simply double-click `flash_monitor.bat` in the root folder).*

---

## 🩺 System Health Diagnostics

To verify that your entire environment, Python libraries, API keys, and configurations are ready, run the official health checker:

```powershell
python scripts/check_system.py
```
This runs 8 comprehensive checks (Python version, virtual environment, dependencies, `.env` settings, audio tools, fleet configs, and serial ports) and reports a clean pass/fail status.

---

## 📖 In-Depth Documentation

* 📐 **[System Architecture & Data Flow](documentation/ARCHITECTURE_AND_DATA_FLOW.md)**: Deep dive into the audio pipeline, Redis caching, and hospital API endpoints.
* 🚦 **[Speaker Modes Guide](documentation/MODES_UPDATE_STEP_BY_STEP_GUIDE.md)**: How Online, Standby, and Offline states transition smoothly.
* ☁️ **[Cloud Deployment Guide](documentation/KVM2_DEPLOYMENT_GUIDE.md)**: Step-by-step instructions for deploying to Linux servers with Docker and Nginx SSL.
* 🔊 **[Audio Jitter & Latency Details](documentation/voice_jitter_technical_details.md)**: Explains the FreeRTOS audio buffers and how stutter is eliminated.
* 🔧 **[Optimization History](documentation/SYSTEM_OPTIMIZATION_AND_FIXES_SUMMARY.md)**: Record of previous memory optimizations and firmware stability patches.

---

## 🔒 Security & Privacy Notice
* All voice biometric evaluations are conducted on-device and at the local edge relay.
* Live patient records and credentials are never stored in public repositories.
* Use strong, private API keys in `.env` for production deployments.
