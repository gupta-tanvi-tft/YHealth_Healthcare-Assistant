# API Requirements & Execution Logic
## Complete Integration Guide for Database & Backend Engineers

> **Document Purpose:** Clear, definitive breakdown of the exact APIs required, the system architecture, and the step-by-step logic executed from the moment a smart speaker powers on to live conversation.

---

## 1. System Architecture: How It Works

The core philosophy is **Role-Agnostic Hardware**:
* The speaker does **not** know if it belongs to a doctor or a patient.
* The speaker only knows its hardware serial number: **`device_id`** (its Wi-Fi MAC: e.g., `3485188f01a0`).
* When the speaker connects, the backend asks the **Mapping Database**: *"Who does `3485188f01a0` belong to?"*
* If it belongs to a Doctor, the backend runs the **Doctor Co-Pilot** flow.
* If it belongs to a Patient, the backend runs the **Patient Companion** flow.

```
       ┌───────────────────────────┐
       │     ESP32 Smart Speaker   │
       │   (Only knows device_id)  │
       └─────────────┬─────────────┘
                     │
                     │ WebSocket Connect: /ws/device/{device_id}
                     ▼
       ┌───────────────────────────┐
       │   FastAPI Speaker Backend │
       └─────────────┬─────────────┘
                     │
                     │ 1. Calls API 1: GET /api/devices/{device_id}
                     ▼
       ┌───────────────────────────┐
       │   Fleet Mapping Database  │
       │  (Returns Role & Role ID) │
       └─────────────┬─────────────┘
                     │
         ┌───────────┴───────────┐
         ▼                       ▼
    [Role: HCP (Doctor)]    [Role: PATIENT]
         │                       │
         ├─► Call API 3 (Roster) └─► Call API 5 (Patient Summary)
         ├─► Call API 4 (Doctor)
         └─► Call API 5 (Patient on Switch)
```

---

## 2. Master List of API Requirements

Here are the **5 APIs** required to run the entire scaled fleet:

| API # | Endpoint Method & Path | Status | Caller | Purpose |
| :--- | :--- | :---: | :--- | :--- |
| **API 1** | `GET /api/devices/{device_id}` | 🔴 **NEW (DB Team builds)** | Speaker Backend | Resolves who the speaker belongs to (`HCP` or `PATIENT`) |
| **API 2** | `POST /api/devices/bind` | 🔴 **NEW (DB Team builds)** | Android / MR App | Assigns a physical speaker to a doctor or patient |
| **API 3** | `GET /agent/patients` | 🟢 **EXISTING (Already in code)** | Speaker Backend | Fetches today's scheduled patient roster for the doctor |
| **API 4** | `GET /agent/doctor-chat` | 🟢 **EXISTING (Already in code)** | Speaker Backend | Fetches doctor persona, specialization, and clinic details |
| **API 5** | `GET /persona-hardware` | 🟢 **EXISTING (Already in code)** | Speaker Backend | Fetches a patient's medical records, sugar levels, and medications |

---

## 3. Detailed API Contracts (Inputs & Outputs)

### API 1: Device Assignment Lookup (NEW ⭐)
* **Caller:** Speaker Backend
* **When Called:** Instantly when the speaker turns on and establishes WebSocket connection.
* **Logic:** Backend uses `device_id` to determine whether to launch Doctor Mode or Patient Mode.

* **Request:**
  * **Method:** `GET`
  * **URL:** `/api/devices/{device_id}`
  * **Example:** `/api/devices/3485188f01a0`

* **Response (Assigned to Doctor):**
  ```json
  {
    "success": true,
    "is_assigned": true,
    "role": "HCP",
    "role_id": "6789ebb61a093d60fa691c39",
    "user_name": "Dr. Brij Mohan Makkar",
    "room_or_bed_label": "Consultation Room 1"
  }
  ```

* **Response (Assigned to Patient):**
  ```json
  {
    "success": true,
    "is_assigned": true,
    "role": "PATIENT",
    "role_id": "PAT-99120",
    "user_name": "Ramesh Sharma",
    "room_or_bed_label": "Bed 4 / Home"
  }
  ```

* **Response (Unassigned Speaker):**
  ```json
  {
    "success": true,
    "is_assigned": false,
    "message": "Device not yet assigned to any user."
  }
  ```

---

### API 2: Device Assignment / Binding (NEW ⭐)
* **Caller:** Android Mobile App / Medical Rep (MR) Portal
* **When Called:** When a technician installs the speaker in a clinic and scans its QR code.
* **Logic:** Creates or updates the link between `device_id` and the user in the database.

* **Request:**
  * **Method:** `POST`
  * **URL:** `/api/devices/bind`
  * **Body:**
    ```json
    {
      "device_id": "3485188f01a0",
      "role": "HCP",
      "role_id": "6789ebb61a093d60fa691c39",
      "room_or_bed_label": "Consultation Room 1"
    }
    ```

* **Response (200 OK):**
  ```json
  {
    "success": true,
    "message": "Speaker 3485188f01a0 bound to Dr. Makkar in Consultation Room 1"
  }
  ```

---

### API 3: Doctor's Daily Patient Roster (EXISTING 🟢)
* **Caller:** Speaker Backend
* **When Called:** Right after API 1 confirms `role == 'HCP'`.
* **Logic:** Backend loads today's appointment list into memory/Redis so Gemini recognizes patient names.

* **Request:**
  * **Method:** `GET`
  * **URL:** `/agent/patients?doctor_id={doctor_id}`

* **Response (200 OK):**
  ```json
  {
    "doctor_id": "6789ebb61a093d60fa691c39",
    "patients": [
      {
        "patient_id": "6724a1b89cd1234567890123",
        "name": "Ramesh Sharma",
        "appointment_time": "10:30 AM"
      },
      {
        "patient_id": "6724a1b89cd1234567890124",
        "name": "Sunita Verma",
        "appointment_time": "11:00 AM"
      }
    ]
  }
  ```

---

### API 4: Doctor Persona & Tone (EXISTING 🟢)
* **Caller:** Speaker Backend
* **When Called:** Once per day on first connect (cached in Redis for 24h).
* **Logic:** Supplies Gemini with the doctor's name, specialization, clinic name, and conversational guidelines.

* **Request:**
  * **Method:** `GET`
  * **URL:** `/agent/doctor-chat?doctor_id={doctor_id}`

* **Response (200 OK):**
  ```json
  {
    "doctor_name": "Dr. Brij Mohan Makkar",
    "specialization": "Diabetes Specialist",
    "clinic_name": "Makkar Diabetes Centre, New Delhi",
    "system_prompt": "You are Dr. Makkar's clinical co-pilot. Keep responses concise, objective, and clinical."
  }
  ```

---

### API 5: Patient Medical Persona & Summary (EXISTING 🟢)
* **Caller:** Speaker Backend
* **When Called:**
  * **In Doctor Mode:** When the doctor says: *"Switch to Ramesh Sharma"*.
  * **In Patient Mode:** Immediately on boot if API 1 returned `role == 'PATIENT'`.
* **Logic:** Fetches conditions, latest blood sugar / BP readings, and current medications.

* **Request:**
  * **Method:** `GET`
  * **URL:** `/persona-hardware?patient_id={patient_id}`

* **Response (200 OK):**
  ```json
  {
    "patient_id": "6724a1b89cd1234567890123",
    "name": "Ramesh Sharma",
    "age": 58,
    "diagnoses": ["Type 2 Diabetes", "Hypertension"],
    "vitals": {
      "fasting_sugar": "162 mg/dL",
      "hba1c": "8.4%",
      "bp": "138/88"
    },
    "medications": [
      { "drug": "Metformin", "dose": "1000mg twice daily" }
    ]
  }
  ```

---

## 4. Step-by-Step Execution Logic

### Step 1: Boot & Wi-Fi Connection (Hardware)
1. Speaker turns on.
2. Checks internal flash memory (NVS) for saved Wi-Fi SSID and password.
3. If found, connects to the local Wi-Fi. (LED turns Solid Green).
4. *If not found:* Speaker starts SoftAP Captive Portal (LED breathes Blue). The user enters Wi-Fi via an Android phone. Credentials are saved locally in the chip.

### Step 2: Agnostic Handshake (Hardware ➔ Backend)
1. Speaker opens WebSocket:
   ```http
   GET ws://backend.yhealth.me/ws/device/3485188f01a0
   ```
2. Hardware does **not** send any doctor or patient ID. It only sends its own `device_id`.

### Step 3: Dynamic Identity Resolution (Backend ➔ DB)
1. FastAPI backend receives connection from `3485188f01a0`.
2. Backend calls **API 1**: `GET /api/devices/3485188f01a0`.
3. If `is_assigned == false`: Backend sends an audio greeting: *"This speaker is not yet registered. Please scan the QR code to set up."* and closes socket.
4. If `is_assigned == true`: Backend checks the `role`:
   * **Branch A (Doctor):** If `role == "HCP"`
   * **Branch B (Patient):** If `role == "PATIENT"`

### Step 4A: Execution Flow for Doctor (`Role: HCP`)
1. Backend calls **API 4**: Fetches Dr. Makkar's persona and clinic prompt.
2. Backend calls **API 3**: Fetches today's patient roster (`Ramesh Sharma`, `Sunita Verma`).
3. Backend starts Gemini Live session with Doctor instructions.
4. Doctor says: *"Hello, who is my first patient?"* ➔ Gemini answers: *"Good morning Dr. Makkar, your first patient is Ramesh Sharma at 10:30 AM."*
5. Doctor says: *"Switch to Ramesh"* ➔ Backend calls **API 5**, loads Ramesh's HbA1c and medications into Gemini context.

### Step 4B: Execution Flow for Patient (`Role: PATIENT`)
1. Backend calls **API 5** using `role_id` (`patient_id`): Loads patient health profile directly.
2. Backend starts Gemini Live session with Patient Companion instructions (empathetic, warm tone, medication alarms).
3. Patient says: *"Did I take my Metformin today?"* ➔ Gemini checks medical schedule and responds: *"Good morning Ramesh ji, you need to take 1000mg Metformin after your breakfast."*

---

## 5. Summary of Roles & Responsibilities

* **Database Team's Job:**
  * Build **API 1** (`GET /api/devices/{device_id}`)
  * Build **API 2** (`POST /api/devices/bind`)
  * Store mappings in the database (linking `device_id` to `doctor_id` / `patient_id` and `room`).

* **Our Job (Hardware & Relay Backend):**
  * Hardware connects to `/ws/device/{device_id}`.
  * Backend calls **API 1**, inspects the role, and routes to either Doctor Co-Pilot or Patient Companion using the clinical APIs we already have!
