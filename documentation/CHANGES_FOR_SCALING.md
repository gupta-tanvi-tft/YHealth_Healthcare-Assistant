# Changes for Scaling: Hardware & Backend Architecture Guide
## Complete Code & Logic Transformation for Dynamic Role Assignment & Provisioning

> **Document Purpose:** Self-contained, brand-new specification documenting the exact logic and code changes required to scale the YHealth system from hardcoded single-doctor prototypes to a dynamic multi-tenant fleet of smart speakers (Doctors & Patients).
> **Status:** Architecture Blueprint & Implementation Guide (No code has been executed or altered yet).

---

## 1. The Core Problem: The "Hard Truth" in Current Code

In the current prototype:
1. **The Backend has a Hardcoded Doctor Identity:**
   * In `speaker-backend/server.py`, the system is locked to `DEFAULT_DOCTOR_ID = "6789ebb61a093d60fa691c39"`.
   * When any smart speaker connects, the backend unconditionally treats it as Dr. Brij Mohan Makkar.
   * If you need to deploy the speaker for a **Patient** or a **different Doctor**, you are forced to edit environment files and restart the entire cloud server.
2. **The Hardware is Hardcoded to Look for a Doctor:**
   * In `hardware/main/main.c`, the ESP32 initiates WebSocket handshakes via:
     `ws://host:port/ws/live/{DOCTOR_ID}?device_id=...`
   * The firmware is burned with the doctor's identity at flash time.
3. **The Wi-Fi Credentials are Stored in Plain Code:**
   * In `hardware/main/wifi_driver/wifi_connect.h`, the Wi-Fi SSID is hardcoded to `"TFTus-WiFi"` and password to `"TFTus@123#$"`.
   * In `hardware/sdkconfig`, credentials fallback to `"iPhone"` / `"12348741"`.

---

## 2. The Scaled Vision: Role-Agnostic Hardware + Dynamic Backend

Instead of burning identities into code:
1. **The Speaker only knows its own Device ID (Factory MAC):** e.g., `3485188f01a0`. It does NOT know who owns it.
2. **The Speaker connects to a generic endpoint:**
   ```http
   GET /ws/device/{device_id}
   ```
3. **The Backend resolves the role dynamically on handshake:**
   * Looks up `device_id` in a central `Mapping DB`.
   * **If Role == "HCP" (Doctor):** Loads doctor persona, calls API 1 (Patient Roster), enables patient switching tools (`switch_patient`) and SOAP note transcription.
   * **If Role == "PATIENT":** Loads patient medical persona via API 2, loads medication routines, and enforces empathetic patient companion conversation.
   * **If Unassigned:** Tells the user: *"Speaker is unassigned. Please scan the QR code to register."*
4. **Wi-Fi is Dynamic & HIPAA-Compliant:**
   * The Wi-Fi password is **never sent to or stored in any cloud database**.
   * The Wi-Fi credentials live **only inside the speaker's encrypted local flash memory (NVS)**, configured via an Android App or Captive Portal.

---

## 3. Architecture & Data Flow

```mermaid
sequenceDiagram
    autonumber
    actor User as Doctor or Patient
    participant ESP as ESP32 Speaker (Role-Agnostic)
    participant NVS as Local Hardware NVS Flash
    participant Svr as FastAPI Backend (/ws/device)
    participant DB as Fleet Mapping DB
    participant ExtAPI as YHealth EMR / Persona API
    participant AI as Gemini Live Relay

    Note over User,NVS: Step 1: Wi-Fi Setup (Local Only)
    User->>ESP: Connects via SoftAP / Android App
    ESP->>NVS: Save Wi-Fi SSID & Password in NVS
    ESP->>ESP: Connects to local Clinic / Home Wi-Fi

    Note over ESP,AI: Step 2: Agnostic Connection
    ESP->>Svr: Connect WebSocket: /ws/device/3485188f01a0
    Svr->>DB: Query device_id "3485188f01a0"
    DB-->>Svr: Returns {role: "HCP", role_id: "DOC-404", name: "Dr. Makkar", room: "Room 1"}

    alt Assigned to Doctor (HCP)
        Note over Svr,AI: Step 3A: Doctor Co-Pilot Flow
        Svr->>ExtAPI: GET /agent/patients (Fetch Doctor's Daily Patient List)
        ExtAPI-->>Svr: Return scheduled patients
        Svr->>ExtAPI: GET /agent/doctor-chat (Fetch Doctor Persona)
        ExtAPI-->>Svr: Return Doctor Persona
        Svr->>AI: Init Gemini Live with Doctor Tools (switch_patient, soap_note)
        Svr-->>ESP: Connection Accepted (Mode: Doctor Co-Pilot)
    else Assigned to Patient
        Note over Svr,AI: Step 3B: Patient Companion Flow
        Svr->>ExtAPI: GET /persona-hardware (Fetch Patient Health Summary)
        ExtAPI-->>Svr: Return Care Plan, Medications & History
        Svr->>AI: Init Gemini Live with Patient Companion Persona
        Svr-->>ESP: Connection Accepted (Mode: Patient Companion)
    end

    Note over ESP,AI: Step 4: Live Audio Streaming
    ESP->>Svr: Stream 16kHz PCM Audio Chunks
    Svr->>AI: Forward to Gemini Live
    AI-->>Svr: Return Synthesized Speech (24kHz -> 16kHz)
    Svr-->>ESP: Playback Audio Frame
```

---

## 4. Required Databases & Relational Schema

To support 1-to-many relationships (e.g., 1 doctor having multiple smart speakers across Consultation Room 1, Consultation Room 2, and Procedure Room), we introduce 3 tables:

### 1. Inventory DB (`inventory`)
Stores physical warehouse hardware assets:
```sql
CREATE TABLE inventory (
    device_id VARCHAR(32) PRIMARY KEY,       -- Hardware MAC: e.g. "3485188f01a0"
    mac_address VARCHAR(17) UNIQUE NOT NULL, -- "34:85:18:8F:01:A0"
    purchase_date DATE NOT NULL,
    firmware_version VARCHAR(16) NOT NULL,   -- e.g. "v1.2.0"
    cost DECIMAL(10,2),
    condition VARCHAR(16) DEFAULT 'WORKING', -- 'WORKING', 'NOT_WORKING', 'REPAIR'
    is_assigned BOOLEAN DEFAULT FALSE,
    assigned_at TIMESTAMP NULL,
    rma_tracking_id VARCHAR(64) NULL         -- Return Merchandise Authorization
);
```

### 2. Mapping DB (`device_mappings`)
Maintains dynamic bindings between hardware and users:
```sql
CREATE TABLE device_mappings (
    mapping_id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id VARCHAR(32) UNIQUE NOT NULL,   -- Each physical speaker has 1 active mapping
    role VARCHAR(16) NOT NULL,               -- 'HCP' or 'PATIENT'
    role_id VARCHAR(64) NOT NULL,            -- Doctor ID ('DOC-404') or Patient ID ('PAT-101')
    room_or_bed_label VARCHAR(64),          -- 'Room 101', 'ICU Bed 4' (Enables 1 doctor to have many speakers)
    wifi_ssid VARCHAR(32) NULL,              -- Optional network name for fleet diagnostics
    status VARCHAR(16) DEFAULT 'STANDBY',    -- 'ON', 'OFF', 'STANDBY'
    last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(device_id) REFERENCES inventory(device_id)
);
```

### 3. User DB (`users`)
Stores doctors and patients:
```sql
CREATE TABLE users (
    user_id VARCHAR(64) PRIMARY KEY,         -- Matches role_id: 'DOC-404' or 'PAT-101'
    user_name VARCHAR(128) NOT NULL,
    phone_number VARCHAR(20) NOT NULL,
    role VARCHAR(16) NOT NULL,               -- 'HCP' or 'PATIENT'
    enrolled_program VARCHAR(64) NULL,       -- e.g. 'Diabetes Reversal Program'
    email VARCHAR(128) NOT NULL,
    gemini_tokens_consumed INTEGER DEFAULT 0
);
```

---

## 5. Detailed Code Changes: Hardware Level (`hardware/`)

### Change 1: Remove Hardcoded Wi-Fi Credentials
* **File:** `hardware/main/wifi_driver/wifi_connect.h`
* **Lines:** 20–26

#### Current Code:
```c
#define CLINIC_WIFI_SSID "TFTus-WiFi"      // <-- Hardcoded Clinic Wi-Fi Name
#define CLINIC_WIFI_PASSWORD "TFTus@123#$" // <-- Hardcoded Clinic Wi-Fi Password

#define CLINIC_HOTSPOT_SSID "TFTus-WiFi"  // <-- Mobile Hotspot
#define CLINIC_HOTSPOT_PASS "TFTus@123#$" // <-- Mobile Hotspot Password
```

#### New Scalable Code:
```c
// Empty default strings enforce dynamic setup via NVS / SoftAP Captive Portal
#define CLINIC_WIFI_SSID ""      
#define CLINIC_WIFI_PASSWORD "" 

#define CLINIC_HOTSPOT_SSID ""  
#define CLINIC_HOTSPOT_PASS "" 
```
* **Logic:** When `s_has_nvs_wifi` is false and default credentials are empty, the firmware immediately calls `captive_portal_start()`, broadcasting an AP hotspot (`YHealth-Speaker-Setup`) so the user can enter Wi-Fi credentials from an Android phone.

---

### Change 2: Decouple WebSocket Connection from Doctor ID
* **File:** `hardware/main/main.c`
* **Lines:** 590–600

#### Current Code:
```c
// Hardcoded: The speaker forces DOCTOR_ID into the URL path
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
// Scalable: The speaker connects ONLY using its hardware device_id
if (eff_tls || strcmp(eff_port, "443") == 0) {
  snprintf(ws_url, sizeof(ws_url), "wss://%s/ws/device/%s?firmware=%s&ssid=%s",
           eff_host, s_device_id, "v1.2.0", ssid);
} else {
  snprintf(ws_url, sizeof(ws_url), "ws://%s:%s/ws/device/%s?firmware=%s&ssid=%s",
           eff_host, eff_port, s_device_id, "v1.2.0", ssid);
}
```
* **Logic:** The hardware no longer knows or cares whether it belongs to Dr. Makkar or Patient Ramesh. It presents its hardware serial number (`s_device_id`) to the server and lets the cloud backend decide its persona.

---

## 6. Detailed Code Changes: Backend Level (`speaker-backend/`)

### Change 1: Create Database Helper Module (`fleet_db.py`)
* **New File:** `speaker-backend/fleet_db.py`

#### Code:
```python
import sqlite3
from typing import Optional, Dict

DB_FILE = "fleet_management.db"

def get_device_mapping(device_id: str) -> Optional[Dict]:
    """
    Looks up device assignment dynamically from the database.
    """
    with sqlite3.connect(DB_FILE) as conn:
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

def update_device_heartbeat(device_id: str, status: str = "ON", wifi_ssid: Optional[str] = None):
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE device_mappings 
            SET status = ?, wifi_ssid = COALESCE(?, wifi_ssid), last_seen_at = CURRENT_TIMESTAMP
            WHERE device_id = ?
        """, (status, wifi_ssid, device_id))
        conn.commit()
```

---

### Change 2: Dynamic WebSocket Routing in `server.py`
* **File:** `speaker-backend/server.py`
* **Remove / Deprecate:** Global constants `DEFAULT_DOCTOR_ID` and `PATIENTS_API_DOCTOR_ID`.
* **Add Dynamic Endpoint:**

#### Code:
```python
from fleet_db import get_device_mapping, update_device_heartbeat

@app.websocket("/ws/device/{device_id}")
async def websocket_device_endpoint(websocket: WebSocket, device_id: str):
    """
    Dynamic Multi-Tenant WebSocket Endpoint:
    Inspects device_id, determines whether speaker is Doctor or Patient,
    and dispatches session dynamically.
    """
    await websocket.accept()
    
    # 1. Fetch dynamic assignment
    mapping = get_device_mapping(device_id)
    if not mapping:
        logger.warning(f"Device {device_id} connected but has no active assignment in Mapping DB.")
        await websocket.send_json({
            "event": "device_unassigned",
            "message": f"Speaker {device_id} is not configured. Please assign in MR Portal."
        })
        await websocket.close(code=1008)
        return

    role = mapping["role"]        # "HCP" or "PATIENT"
    role_id = mapping["role_id"]  # "DOC-404" or "PAT-101"
    user_name = mapping["user_name"]
    room = mapping.get("room_or_bed_label", "Default Room")

    logger.info(f"Connected Speaker {device_id} -> Role: {role} | Assignee: {user_name} ({role_id}) | Room: {room}")
    update_device_heartbeat(device_id, "ON")

    # 2. Dynamic Route Execution
    try:
        if role == "HCP":
            # Execute Doctor Workflow
            await run_doctor_copilot_session(
                websocket=websocket, 
                device_id=device_id, 
                doctor_id=role_id, 
                doctor_name=user_name,
                room=room
            )
        elif role == "PATIENT":
            # Execute Patient Workflow
            await run_patient_companion_session(
                websocket=websocket, 
                device_id=device_id, 
                patient_id=role_id, 
                patient_name=user_name
            )
        else:
            logger.error(f"Unrecognized role '{role}' for device {device_id}")
            await websocket.close(code=1008)
    finally:
        update_device_heartbeat(device_id, "STANDBY")
```

---

## 7. Operational Workflow: How an MR or Admin Configures a Speaker

```mermaid
flowchart TD
    A[Unbox Brand New Speaker] --> B[Power On: Device enters SoftAP Portal Mode]
    B --> C[MR opens Android App or scans QR code]
    C --> D[Enter Clinic Wi-Fi SSID & Password via App]
    D --> E[Credentials saved in Speaker NVS Flash]
    E --> F[Speaker connects to Internet: LED turns Solid Green]
    F --> G[MR selects: Assign to Doctor Dr. Makkar - Room 102]
    G --> H[Mapping DB records: device_id -> DOC-404]
    H --> I[Speaker connects to /ws/device/device_id: Ready to use!]
```

1. **Unboxing:** The speaker has no Wi-Fi credentials in flash memory.
2. **Wi-Fi Setup:** It boots with a breathing blue LED (SoftAP). The MR or clinic nurse opens the Android setup app, picks "Clinic-Wi-Fi", enters password.
3. **Local Commit:** Speaker saves Wi-Fi credentials into its encrypted NVS chip. It connects to Wi-Fi. (No Wi-Fi password is ever sent to the cloud).
4. **Cloud Assignment:** The MR scans the QR code on the bottom of the speaker (its `device_id`). In the MR Web Dashboard, the MR picks:
   * **Assign to:** Dr. Makkar (`DOC-404`)
   * **Location:** Consultation Room 1
5. **Immediate Activation:** The speaker connects to `/ws/device/{device_id}`. The backend queries `Mapping DB`, sees Dr. Makkar, loads his patient roster, and the speaker greets the doctor: *"Hello Dr. Makkar, your morning clinic is ready."*

---

## 8. Summary of Benefits

| Feature | Prototype (Current) | Scalable Architecture (New) |
| :--- | :--- | :--- |
| **Doctor / Patient Switch** | Requires code edit & server restart | Change 1 database row in MR portal; instantaneous |
| **Multiple Speakers per Doctor** | Impossible (hardcoded 1-to-1) | Fully supported via `room_or_bed_label` |
| **Wi-Fi Passwords** | Hardcoded in C header file | Stored only in local hardware NVS; 100% HIPAA safe |
| **Firmware Reusability** | Must compile unique binary per doctor | 1 universal binary flashed to all factory units |
