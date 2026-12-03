# Dynamic Fleet Architecture & Scaling Implementation Specification
## Complete Hardware (ESP32-S3) & Backend (FastAPI / Redis) Engineering Guide

> **Document Version:** 1.0.0  
> **Status:** Architecture Blueprint & Exact Code-Level Specification  
> **Target Systems:** `hardware/` (ESP-IDF v5.x C/FreeRTOS) & `speaker-backend/` (FastAPI / Redis / SQLite)

---

## 1. Executive Summary & Problem Definition

### Current Limitation ("Hard Truth"):
In the current system:
1. **Hardcoded IDs on Backend:** In `speaker-backend/server.py`, the doctor ID is hardcoded to `DEFAULT_DOCTOR_ID = "6789ebb61a093d60fa691c39"` (or `DOC-404`). If the speaker connects, the entire backend is locked into this single doctor. Changing the doctor or switching to a patient mode requires manually altering environment variables and restarting the cloud server.
2. **Hardcoded Routing on Hardware:** In `hardware/main/main.c`, the ESP32 initiates WebSocket handshakes using `CONFIG_ASSISTANT_DOCTOR_ID` embedded in the URL: `ws://host:port/ws/live/{DOCTOR_ID}?device_id=...`. The hardware is hardwired to know its owner's identity at flash time.
3. **Hardcoded Wi-Fi Credentials:** In `hardware/main/wifi_driver/wifi_connect.h`, `CLINIC_WIFI_SSID` is set to `"TFTus-WiFi"`. Flashing a device for a new clinic requires recompiling the C code.

### The Scalable Solution:
1. **Device Identity Decoupling:** The speaker **only knows its own `device_id`** (its unique factory Wi-Fi MAC address: e.g., `3485188f01a0`).
2. **Hardware Connects Agnostically:** The speaker connects to:
   ```http
   GET /ws/device/{device_id}
   ```
   It does not specify who owns it or whether it is acting as a Doctor Co-Pilot or a Patient Companion.
3. **Backend Dynamic Lookup (Zero Hardcoding):** Upon WebSocket connection, the backend inspects the `Mapping DB` using `device_id`:
   * If assigned to `Role: HCP`, `Role ID: DOC-404` -> Loads Doctor Persona, fetches clinic patient roster via API 1, initializes tool definitions for patient switching, and prepares clinical transcription.
   * If assigned to `Role: Patient`, `Role ID: PAT-101` -> Loads Patient Persona via API 2, loads daily medication regimens, and locks persona strictly into patient companion mode.
   * If `Not-Assigned` -> Greets user with setup instructions ("Speaker SPK-102 is unassigned. Please scan the QR code to assign this device.").
4. **Dynamic Wi-Fi via NVS & SoftAP:** Wi-Fi credentials are saved exclusively into the ESP32's encrypted Non-Volatile Storage (NVS) using an Android app or SoftAP Captive Portal. No Wi-Fi credentials ever touch the cloud database.

---

## 2. Master System Interaction Sequence

```mermaid
sequenceDiagram
    autonumber
    actor Tech as MR / Clinic IT
    participant Phone as Android / SoftAP Portal
    participant ESP as ESP32-S3 Speaker
    participant Svr as FastAPI Backend (/ws/device)
    participant MapDB as Fleet Mapping DB
    participant ExtAPI as YHealth EMR / Persona API
    participant AI as Gemini Live Relay

    Note over Tech,ESP: 1. Dynamic Wi-Fi Setup (Local Only)
    Tech->>Phone: Select Clinic Wi-Fi & Enter Password
    Phone->>ESP: Post Credentials via SoftAP / BLE
    ESP->>ESP: Commit SSID & Password to local NVS Flash
    ESP->>ESP: Reboots & Connects to Clinic Wi-Fi (Green LED)

    Note over Tech,MapDB: 2. Assignment via MR Fleet Portal
    Tech->>MapDB: Bind device_id "3485188f01a0" to Doctor "DOC-404" (Room 102)

    Note over ESP,AI: 3. Dynamic Hardware Boot & Routing
    ESP->>Svr: Connect WebSocket /ws/device/3485188f01a0
    Svr->>MapDB: Query device_id "3485188f01a0"
    MapDB-->>Svr: Return {role: "HCP", role_id: "DOC-404", room: "Room 102"}
    
    alt Role is Doctor (HCP)
        Svr->>ExtAPI: GET /agent/patients (Doctor Roster)
        ExtAPI-->>Svr: Return 15 Scheduled Patients
        Svr->>ExtAPI: GET /agent/doctor-chat (Doctor Persona)
        ExtAPI-->>Svr: Return Dr. Makkar Persona
        Svr->>AI: Initialize Gemini Live with Doctor System Instructions & Tools
        Svr-->>ESP: Handshake Accepted (Role: HCP, Doctor: Dr. Makkar)
    else Role is Patient
        Svr->>ExtAPI: GET /persona-hardware (Patient Medical Persona)
        ExtAPI-->>Svr: Return Patient Health Summary & Care Plan
        Svr->>AI: Initialize Gemini Live with Patient Companion Instructions
        Svr-->>ESP: Handshake Accepted (Role: Patient, Patient: Ramesh Kumar)
    end

    Note over ESP,AI: 4. Real-time Conversational Session
    ESP->>Svr: Stream 16kHz PCM Audio Chunks
    Svr->>AI: Stream Audio to Gemini Live
    AI-->>Svr: Stream Synthesized Response Audio
    Svr-->>ESP: Paced 16kHz Audio Frame Playback
```

---

## 3. Database Schema Implementation (Fleet & Mapping)

The backend introduces 3 lightweight SQLite / PostgreSQL relational tables:

```sql
-- 1. Hardware Inventory Table (Factory Master)
CREATE TABLE inventory (
    device_id VARCHAR(32) PRIMARY KEY,       -- Factory MAC: e.g. "3485188f01a0"
    mac_address VARCHAR(17) UNIQUE NOT NULL, -- Formatted: "34:85:18:8F:01:A0"
    purchase_date DATE NOT NULL,
    firmware_version VARCHAR(16) NOT NULL,   -- e.g. "v1.2.0"
    cost DECIMAL(10,2),
    condition VARCHAR(16) DEFAULT 'WORKING', -- 'WORKING', 'DEFECTIVE', 'REPAIR'
    is_assigned BOOLEAN DEFAULT FALSE,
    assigned_at TIMESTAMP NULL,
    rma_tracking_id VARCHAR(64) NULL
);

-- 2. Fleet Mapping Table (1-to-Many Dynamic Bindings)
CREATE TABLE device_mappings (
    mapping_id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id VARCHAR(32) UNIQUE NOT NULL,   -- 1 Speaker can only have 1 active assignment
    role VARCHAR(16) NOT NULL,               -- 'HCP' or 'PATIENT'
    role_id VARCHAR(64) NOT NULL,            -- 'DOC-404' or 'PAT-101'
    room_or_bed_label VARCHAR(64),          -- 'Room 3', 'ICU Bed 12'
    wifi_ssid VARCHAR(32) NULL,              -- Safe: Network name for tech support
    status VARCHAR(16) DEFAULT 'STANDBY',    -- 'ON', 'OFF', 'STANDBY'
    last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(device_id) REFERENCES inventory(device_id)
);

-- 3. User Directory (Doctors & Patients)
CREATE TABLE users (
    user_id VARCHAR(64) PRIMARY KEY,         -- Matches role_id: 'DOC-404'
    user_name VARCHAR(128) NOT NULL,
    phone_number VARCHAR(20) NOT NULL,
    role VARCHAR(16) NOT NULL,               -- 'HCP' or 'PATIENT'
    enrolled_program VARCHAR(64) NULL,       -- For Patients: e.g. 'Diabetes Reversal'
    email VARCHAR(128) NOT NULL,
    gemini_tokens_consumed INTEGER DEFAULT 0
);
```

---

## 4. Hardware Level Code Changes (`hardware/`)

### 4.1. File: `hardware/main/wifi_driver/wifi_connect.h`
#### Current Code (Lines 20–25):
```c
#define CLINIC_WIFI_SSID "TFTus-WiFi"      // <-- Hardcoded Clinic Wi-Fi Name
#define CLINIC_WIFI_PASSWORD "TFTus@123#$" // <-- Hardcoded Clinic Wi-Fi Password

#define CLINIC_HOTSPOT_SSID "TFTus-WiFi"  // <-- Mobile Hotspot
#define CLINIC_HOTSPOT_PASS "TFTus@123#$" // <-- Mobile Hotspot Password
```
#### New Scalable Code:
```c
// Leave blank to enforce Dynamic Provisioning via NVS / SoftAP
#define CLINIC_WIFI_SSID ""      
#define CLINIC_WIFI_PASSWORD "" 

#define CLINIC_HOTSPOT_SSID ""  
#define CLINIC_HOTSPOT_PASS "" 
```
*Why:* If NVS contains no credentials, the device immediately transitions into **SoftAP Captive Portal Mode**, glowing blue, waiting for the Android app or MR to provision it.

---

### 4.2. File: `hardware/main/main.c` (WebSocket Connection Logic)
#### Current Code (Lines 590–600):
```c
// Hardware embeds DOCTOR_ID directly into the path:
if (eff_tls || strcmp(eff_port, "443") == 0) {
  snprintf(ws_url, sizeof(ws_url), "wss://%s/ws/live/%s?device_id=%s&rssi=%d&ssid=%s",
           eff_host, DOCTOR_ID, s_device_id, rssi, ssid);
} else {
  snprintf(ws_url, sizeof(ws_url), "ws://%s:%s/ws/live/%s?device_id=%s&rssi=%d&ssid=%s",
           eff_host, eff_port, DOCTOR_ID, s_device_id, rssi, ssid);
}
```
#### New Scalable Code:
```c
// Hardware connects ONLY with its factory device_id:
if (eff_tls || strcmp(eff_port, "443") == 0) {
  snprintf(ws_url, sizeof(ws_url), "wss://%s/ws/device/%s?firmware=%s&ssid=%s",
           eff_host, s_device_id, "v1.2.0", ssid);
} else {
  snprintf(ws_url, sizeof(ws_url), "ws://%s:%s/ws/device/%s?firmware=%s&ssid=%s",
           eff_host, eff_port, s_device_id, "v1.2.0", ssid);
}
```
*Why:* The hardware now operates completely agnostic of whether it is serving Dr. Makkar or a cardiac patient.

---

## 5. Backend Level Code Changes (`speaker-backend/`)

### 5.1. Database Abstraction Layer: `speaker-backend/fleet_db.py` (New File)
A lightweight repository pattern to resolve device mappings dynamically:

```python
# speaker-backend/fleet_db.py
import sqlite3
from typing import Optional, Dict

DB_PATH = "fleet_management.db"

def get_device_assignment(device_id: str) -> Optional[Dict]:
    """
    Look up the assigned doctor or patient for a physical speaker.
    Returns None if device is not registered or not assigned.
    """
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        query = """
            SELECT 
                m.device_id,
                m.role,
                m.role_id,
                m.room_or_bed_label,
                u.user_name,
                u.enrolled_program
            FROM device_mappings m
            LEFT JOIN users u ON m.role_id = u.user_id
            WHERE m.device_id = ?
        """
        cursor.execute(query, (device_id,))
        row = cursor.fetchone()
        return dict(row) if row else None

def update_device_status(device_id: str, status: str, wifi_ssid: Optional[str] = None):
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE device_mappings 
            SET status = ?, wifi_ssid = COALESCE(?, wifi_ssid), last_seen_at = CURRENT_TIMESTAMP
            WHERE device_id = ?
        """, (status, wifi_ssid, device_id))
        conn.commit()
```

---

### 5.2. File: `speaker-backend/server.py`
#### Current Code (Lines 66–70):
```python
DEFAULT_DOCTOR_ID = os.getenv("DEFAULT_DOCTOR_ID", "6789ebb61a093d60fa691c39")
PATIENTS_API_DOCTOR_ID = os.getenv("PATIENTS_API_DOCTOR_ID", "6789ebb61a093d60fa691c39")
DEFAULT_DOCTOR_NAME = os.getenv("DEFAULT_DOCTOR_NAME", "Brij Mohan Makkar")
```

#### New Scalable Code:
Replace single global doctor constants with dynamic device resolver endpoint:

```python
# speaker-backend/server.py
from fleet_db import get_device_assignment, update_device_status

@app.websocket("/ws/device/{device_id}")
async def websocket_device_stream(websocket: WebSocket, device_id: str):
    """
    Dynamic Hardware Entrypoint:
    Agnostic of doctor or patient at connect time. Resolves role dynamically via Fleet DB.
    """
    await websocket.accept()
    
    # 1. Resolve Device Assignment from Database
    assignment = get_device_assignment(device_id)
    if not assignment:
        logger.warning(f"Device {device_id} connected but has no active assignment!")
        await websocket.send_json({
            "event": "unassigned",
            "message": f"Device {device_id} is not registered. Please complete provisioning in MR Portal."
        })
        await websocket.close(code=1008)
        return

    role = assignment["role"]          # "HCP" or "PATIENT"
    role_id = assignment["role_id"]    # "DOC-404" or "PAT-101"
    user_name = assignment["user_name"]
    room = assignment.get("room_or_bed_label", "Main")

    logger.info(f"⚡ Device {device_id} mapped to Role: {role} | ID: {role_id} ({user_name}) in {room}")
    update_device_status(device_id, "ON")

    # 2. Branch Session Initialization based on Dynamic Role
    if role == "HCP":
        # Initialize Doctor Co-Pilot Flow
        await handle_doctor_session(websocket, device_id=device_id, doctor_id=role_id, doctor_name=user_name)
    elif role == "PATIENT":
        # Initialize Patient Companion Flow
        await handle_patient_session(websocket, device_id=device_id, patient_id=role_id, patient_name=user_name)
    else:
        logger.error(f"Unknown role {role} for device {device_id}")
        await websocket.close(code=1008)
```

---

## 6. Doctor vs. Patient Runtime Execution Detail

### Path A: If Assigned to a Doctor (`Role: HCP`)
1. **Fetch Doctor Persona:** Backend calls `GET /agent/doctor-chat` using `role_id` (`doctor_id`). Caches persona in Redis for 24 hours.
2. **Fetch Patient Roster (API 1):** Backend calls `GET /agent/patients` with `doctor_id`. Loads today's scheduled appointment list.
3. **Gemini Live System Instruction:** Configures Gemini Live with tools:
   * `switch_patient(patient_name)`: On voice command *"Check Sharma ji"*, it triggers API 2, loads patient medical history, and notifies the doctor.
   * `generate_clinical_soap_note()`: Transcribes medical symptoms, drug dosages, and signs off.

### Path B: If Assigned to a Patient (`Role: PATIENT`)
1. **Fetch Patient Persona (API 2):** Backend calls `GET /persona-hardware` with `patient_id`.
2. **Loads Care Plan & Vitals:** Retrieves target blood sugar thresholds, scheduled insulin injections, dietary restrictions.
3. **Gemini Live System Instruction:** Configures Gemini Live with:
   * Empathetic, calm health companion persona.
   * Daily medication reminder prompts.
   * Emergency trigger: If user reports severe symptoms (e.g., chest pain, hypo shock), immediately prompts doctor alert.

---

## 7. Migration & Rollout Checklist

| Phase | Component | Action Item | Verification Test |
| :--- | :--- | :--- | :--- |
| **Phase 1** | Database | Create SQLite tables (`inventory`, `device_mappings`, `users`). Seed with current device MAC. | `SELECT * FROM device_mappings WHERE device_id = '...'` returns `DOC-404`. |
| **Phase 2** | Backend | Add `fleet_db.py` and implement `/ws/device/{device_id}` in `server.py`. | Connect via Postman/wscat to `/ws/device/test_id` and observe correct persona fetch. |
| **Phase 3** | Hardware | Change `main.c` line 591 to connect to `/ws/device/{device_id}`. Empty hardcoded credentials in `wifi_connect.h`. | Build & flash firmware. Monitor serial monitor `ESP_LOGI` handshake log. |
| **Phase 4** | MR Portal | Build Web Dashboard interface for scanning QR code and changing room / doctor assignment. | Change assignment from `DOC-404` to `PAT-101` in dashboard; reboot speaker; confirm prompt change. |
