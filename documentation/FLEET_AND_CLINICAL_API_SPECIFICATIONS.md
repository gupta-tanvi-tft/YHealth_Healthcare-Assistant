# API Contract & Integration Specifications for Fleet Scaling
## Specifications for Database & Fleet Management Backend Team

> **Audience:** External Database & API Development Team  
> **Purpose:** Defines the exact REST APIs required by the Smart Speaker Hardware & Gemini Relay Backend to operate dynamically without hardcoded IDs.  
> **Status:** Final API Contract Specification

---

## Quick Reference Summary Table

| API # | Endpoint Method & Path | Caller | When Called | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **API 1** | `GET /api/v1/fleet/devices/{device_id}/assignment` | Speaker Backend | On WebSocket connection from speaker | Resolves who the speaker belongs to (`HCP` or `PATIENT`) |
| **API 2** | `POST /api/v1/fleet/devices/{device_id}/heartbeat` | Speaker Backend | Every 30s or on connect/disconnect | Updates speaker online/standby status and current Wi-Fi network |
| **API 3** | `GET /api/v1/clinical/doctors/{doctor_id}/roster` | Speaker Backend | Immediately after API 1 confirms `role == 'HCP'` | Fetches today's scheduled patient list for the doctor |
| **API 4** | `GET /api/v1/clinical/doctors/{doctor_id}/persona` | Speaker Backend | Once per day (cached in Redis) | Fetches the doctor's name, clinic details, tone, and clinical habits |
| **API 5** | `GET /api/v1/clinical/patients/{patient_id}/persona` | Speaker Backend | During doctor consultation switch OR on patient speaker boot | Fetches clinical summary, target HbA1c/BP, medications, and allergies |
| **API 6** | `POST /api/v1/clinical/consultations/soap-notes` | Speaker Backend | When doctor finishes consultation / signs off | Saves generated clinical SOAP note into hospital EHR |
| **API 7** | `POST /api/v1/fleet/provisioning/bind` | Android / MR App | When Medical Rep scans QR code in clinic | Binds a speaker `device_id` to a doctor/patient and room |

---

## Detailed API Specifications

### API 1: Resolve Speaker Assignment
* **Method:** `GET`
* **Path:** `/api/v1/fleet/devices/{device_id}/assignment`
* **Caller:** Speaker Backend (FastAPI)
* **When Called:** The instant the ESP32 speaker powers on and establishes its WebSocket connection.
* **Why it's needed:** The hardware only knows its factory `device_id` (e.g. `3485188f01a0`). The backend calls this API to find out if this speaker is currently acting as a Doctor's Co-Pilot or a Patient's Bedside Companion.

#### Request:
* **Path Parameter:** `device_id` (string, required) - Factory MAC address (e.g., `3485188f01a0`)
* **Headers:**
  ```http
  Authorization: Bearer <BACKEND_SERVICE_TOKEN>
  ```

#### Response (Success - 200 OK):
```json
{
  "success": true,
  "data": {
    "device_id": "3485188f01a0",
    "mac_address": "34:85:18:8F:01:A0",
    "is_assigned": true,
    "role": "HCP",                   // Enum: "HCP" or "PATIENT"
    "role_id": "6789ebb61a093d60fa691c39", // Doctor ID or Patient ID
    "user_name": "Dr. Brij Mohan Makkar",
    "room_or_bed_label": "Consultation Room 1",
    "clinic_name": "Dr. Makkar's Diabetes and Obesity Centre",
    "enrolled_program": null          // Only populated if role == "PATIENT"
  }
}
```

#### Response (Unassigned Device - 200 OK):
```json
{
  "success": true,
  "data": {
    "device_id": "3485188f01a0",
    "is_assigned": false,
    "role": null,
    "role_id": null,
    "message": "Device registered in inventory but not yet assigned to any user."
  }
}
```

---

### API 2: Speaker Heartbeat & Status Telemetry
* **Method:** `POST`
* **Path:** `/api/v1/fleet/devices/{device_id}/heartbeat`
* **Caller:** Speaker Backend
* **When Called:**
  1. As soon as the speaker connects (`status: "ON"`).
  2. Every 30 seconds while connected.
  3. When the speaker disconnects or goes idle (`status: "STANDBY"` or `"OFF"`).
* **Why it's needed:** Allows the clinic and fleet dashboard to know in real-time which speakers are active, online, offline, or experiencing weak Wi-Fi.

#### Request Body:
```json
{
  "status": "ON",                   // Enum: "ON", "STANDBY", "OFF"
  "wifi_ssid": "Apollo_Clinic_5G",  // Public Wi-Fi name (Never password!)
  "firmware_version": "v1.2.0",
  "free_heap_bytes": 184320,
  "uptime_seconds": 3600
}
```

#### Response (200 OK):
```json
{
  "success": true,
  "ota_update_available": false     // Future: triggers background firmware update if true
}
```

---

### API 3: Doctor's Daily Patient Roster
* **Method:** `GET`
* **Path:** `/api/v1/clinical/doctors/{doctor_id}/roster`
* **Caller:** Speaker Backend
* **When Called:** Immediately after API 1 returns `role: "HCP"`.
* **Why it's needed:** When a doctor says *"Let's see Sharma ji"* or *"Who is my next patient?"*, Gemini matches the spoken name against this roster to fetch the correct medical records.

#### Request:
* **Path Parameter:** `doctor_id` (string, required)

#### Response (200 OK):
```json
{
  "success": true,
  "doctor_id": "6789ebb61a093d60fa691c39",
  "date": "2026-11-23",
  "patients": [
    {
      "patient_id": "6724a1b89cd1234567890123",
      "name": "Ramesh Sharma",
      "age": 58,
      "gender": "Male",
      "appointment_time": "10:30 AM",
      "visit_type": "Follow-up",
      "chief_complaint": "Uncontrolled blood sugar and foot numbness"
    },
    {
      "patient_id": "6724a1b89cd1234567890124",
      "name": "Sunita Verma",
      "age": 46,
      "gender": "Female",
      "appointment_time": "11:00 AM",
      "visit_type": "New Consultation",
      "chief_complaint": "Fatigue and weight gain"
    }
  ]
}
```

---

### API 4: Doctor Persona & Clinical Tone
* **Method:** `GET`
* **Path:** `/api/v1/clinical/doctors/{doctor_id}/persona`
* **Caller:** Speaker Backend
* **When Called:** Once per day when a doctor's speaker connects (cached in Redis for 24h).
* **Why it's needed:** Calibrates Gemini to act like this specific doctor's co-pilot, adopting his preferred medical vocabulary, prescription style, and clinic name.

#### Request:
* **Path Parameter:** `doctor_id` (string, required)

#### Response (200 OK):
```json
{
  "success": true,
  "doctor_id": "6789ebb61a093d60fa691c39",
  "doctor_name": "Dr. Brij Mohan Makkar",
  "specialization": "Diabetes & Obesity Specialist",
  "clinic_name": "Dr. Makkar's Diabetes Centre, New Delhi",
  "prescription_language": "Hinglish",
  "preferred_units": {
    "glucose": "mg/dL",
    "blood_pressure": "mmHg"
  },
  "system_instruction_prompt": "You are Dr. Makkar's AI clinical co-pilot. Keep replies concise, medically rigorous, and address the doctor respectfully."
}
```

---

### API 5: Patient Clinical Persona & Care Plan
* **Method:** `GET`
* **Path:** `/api/v1/clinical/patients/{patient_id}/persona`
* **Caller:** Speaker Backend
* **When Called:**
  1. **Doctor Mode:** When the doctor says *"Switch to Sunita Verma"*.
  2. **Patient Mode:** Immediately on boot if API 1 returned `role: "PATIENT"`.
* **Why it's needed:** Injects patient health background (allergies, lab reports, current medicines) so Gemini can answer medical queries or remind the patient about their insulin.

#### Request:
* **Path Parameter:** `patient_id` (string, required)

#### Response (200 OK):
```json
{
  "success": true,
  "patient_id": "6724a1b89cd1234567890123",
  "demographics": {
    "name": "Ramesh Sharma",
    "age": 58,
    "gender": "Male",
    "primary_language": "Hindi / English"
  },
  "diagnoses": ["Type 2 Diabetes Mellitus", "Stage 1 Hypertension"],
  "allergies": ["Sulfa drugs", "Penicillin"],
  "latest_vitals": {
    "fasting_blood_sugar": "162 mg/dL",
    "post_prandial_sugar": "220 mg/dL",
    "hba1c": "8.4%",
    "bp": "138/88 mmHg"
  },
  "current_medications": [
    {
      "drug_name": "Metformin",
      "dosage": "1000 mg",
      "frequency": "Twice daily after meals"
    },
    {
      "drug_name": "Glimepiride",
      "dosage": "2 mg",
      "frequency": "Once daily before breakfast"
    }
  ]
}
```

---

### API 6: Save Consultation SOAP Note
* **Method:** `POST`
* **Path:** `/api/v1/clinical/consultations/soap-notes`
* **Caller:** Speaker Backend
* **When Called:** At the end of a consultation when the doctor signs off (*"Okay, sign off note for Ramesh"*).
* **Why it's needed:** Pushes the finalized clinical documentation generated by Gemini into the hospital EHR database.

#### Request Body:
```json
{
  "doctor_id": "6789ebb61a093d60fa691c39",
  "patient_id": "6724a1b89cd1234567890123",
  "device_id": "3485188f01a0",
  "timestamp": "2026-11-23T11:45:00Z",
  "soap_note": {
    "subjective": "Patient reports persistent numbness in bilateral lower extremities for 3 weeks.",
    "objective": "HbA1c 8.4%. BP 138/88. Monofilament test shows reduced sensation on plantar surface.",
    "assessment": "Type 2 Diabetes with early peripheral neuropathy.",
    "plan": "Increase Metformin to 1000mg BD. Add Gabapentin 100mg nocte. Advised diabetic foot care. Follow-up in 4 weeks."
  }
}
```

#### Response (201 Created):
```json
{
  "success": true,
  "consultation_id": "CONS-98214",
  "status": "SAVED_TO_EHR"
}
```

---

### API 7: Speaker Provisioning & Binding (MR Portal / Android App)
* **Method:** `POST`
* **Path:** `/api/v1/fleet/provisioning/bind`
* **Caller:** Android Mobile App / MR Web Portal (Not the speaker)
* **When Called:** When a Medical Representative (MR) or Hospital IT admin physically installs the speaker in a clinic room and assigns it.
* **Why it's needed:** Links the physical device MAC (`device_id`) to the doctor or patient in the database.

#### Request Body:
```json
{
  "device_id": "3485188f01a0",               // Scanned from QR code on speaker
  "role": "HCP",                             // "HCP" or "PATIENT"
  "role_id": "6789ebb61a093d60fa691c39",    // Doctor ID
  "room_or_bed_label": "Consultation Room 2",// Location label
  "assigned_by_user_id": "MR-EMP-108"        // Audit tracking
}
```

#### Response (200 OK):
```json
{
  "success": true,
  "message": "Device 3485188f01a0 successfully assigned to Dr. Brij Mohan Makkar in Consultation Room 2."
}
```

---

## Complete Data Flow Diagram

```mermaid
flowchart TD
    subgraph MobileApp [Android App / MR Portal]
        MR[Medical Rep scans QR] -->|API 7: Bind device_id to DOC-404| DB[(Fleet & Clinical DB)]
    end

    subgraph Hardware [Smart Speaker ESP32-S3]
        Boot[Speaker Boots Up]
        NVS[(Local NVS Flash)] -->|Load Wi-Fi SSID & Pass| Boot
        Boot -->|Connect WebSocket with device_id| Relay[FastAPI Speaker Backend]
    end

    subgraph Backend [Speaker Backend Server]
        Relay -->|API 1: Get Assignment| DB
        Relay -->|API 2: Send Heartbeat Every 30s| DB
        
        DB -->|Role == HCP| DocFlow[Doctor Co-Pilot Pipeline]
        DB -->|Role == PATIENT| PatFlow[Patient Companion Pipeline]
        
        DocFlow -->|API 3: Fetch Daily Patient Roster| DB
        DocFlow -->|API 4: Fetch Doctor Persona| DB
        DocFlow -->|API 5: On Switch, Fetch Patient Persona| DB
        DocFlow -->|API 6: On Goodbye, Save SOAP Note| DB
        
        PatFlow -->|API 5: Fetch Patient Health Summary| DB
    end
```
