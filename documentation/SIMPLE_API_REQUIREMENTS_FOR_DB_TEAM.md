# Ultra-Simple API Guide (For Database Team)
## Exactly What We Need in 1 Page

> **Goal:** We are removing all hardcoded doctor and patient IDs from the smart speaker.  
> The speaker only knows its own serial number (**`device_id`**).  
> **Your database tells us who the speaker belongs to.**

---

### In Plain English: The 3 Core Questions We Need Answered

```
[Speaker Boots Up]
       │
       ▼
1. "Who do I belong to?"  ───► We call API 1 with device_id
       │
       ├── If Doctor:
       │     ├─► 2. "Who are my patients today?" ───► We call API 2
       │     └─► 3. "Give me Dr. Persona"         ───► We call API 3
       │
       └── If Patient:
             └─► 4. "Give me Patient History"     ───► We call API 4
```

---

### The 4 Main APIs You Need To Build

#### 1. "Who owns this speaker?"
* **Method & URL:** `GET /api/devices/{device_id}`
* **When we call it:** The second the speaker turns on and connects to Wi-Fi.
* **What we send:** Just the device ID in the URL (e.g. `/api/devices/3485188f01a0`).
* **What you return to us:**
  ```json
  {
    "device_id": "3485188f01a0",
    "role": "DOCTOR",          // or "PATIENT"
    "role_id": "DOC-404",      // Doctor ID or Patient ID
    "user_name": "Dr. Makkar", // Person's name
    "room": "Room 101"         // Location
  }
  ```

---

#### 2. "Give me the Doctor's patient list for today"
* **Method & URL:** `GET /api/doctors/{doctor_id}/patients`
* **When we call it:** Right after API 1 tells us this is a Doctor's speaker.
* **What we send:** Doctor's ID (e.g. `/api/doctors/DOC-404/patients`).
* **What you return to us:**
  ```json
  {
    "patients": [
      { "patient_id": "PAT-001", "name": "Ramesh Sharma", "time": "10:30 AM" },
      { "patient_id": "PAT-002", "name": "Sunita Verma", "time": "11:00 AM" }
    ]
  }
  ```

---

#### 3. "Give me the Doctor's details & clinic tone"
* **Method & URL:** `GET /api/doctors/{doctor_id}/persona`
* **When we call it:** Once a day on startup.
* **What we send:** Doctor's ID.
* **What you return to us:**
  ```json
  {
    "doctor_name": "Dr. Brij Mohan Makkar",
    "specialization": "Diabetes Specialist",
    "clinic_name": "Makkar Diabetes Centre",
    "prompt": "You are Dr. Makkar's AI assistant. Keep responses short and professional."
  }
  ```

---

#### 4. "Give me this Patient's health summary & medicines"
* **Method & URL:** `GET /api/patients/{patient_id}/summary`
* **When we call it:**
  * When a Doctor says: *"Switch to Ramesh Sharma"*
  * OR when a Patient's bedside speaker turns on.
* **What we send:** Patient's ID (e.g. `/api/patients/PAT-001/summary`).
* **What you return to us:**
  ```json
  {
    "name": "Ramesh Sharma",
    "age": 58,
    "conditions": ["Diabetes Type 2", "High BP"],
    "sugar_level": "160 mg/dL",
    "medicines": [
      { "name": "Metformin", "dose": "500mg after food" }
    ]
  }
  ```

---

### The 2 Optional APIs (For Later / Saving Data)

#### 5. "Save the consultation note"
* **Method & URL:** `POST /api/consultations/notes`
* **When we call it:** When the doctor finishes consultation and signs off.
* **What we send:**
  ```json
  {
    "doctor_id": "DOC-404",
    "patient_id": "PAT-001",
    "soap_note": "Patient has mild foot numbness. Advised to continue Metformin."
  }
  ```

#### 6. "Update Speaker status (Heartbeat)"
* **Method & URL:** `POST /api/devices/{device_id}/heartbeat`
* **When we call it:** Every 30 seconds to let the dashboard know the speaker is still alive.
* **What we send:**
  ```json
  {
    "status": "ONLINE",
    "wifi_name": "Apollo_Clinic_5G"
  }
  ```

---

### That's It!
* **No passwords in the database:** Wi-Fi passwords stay inside the speaker chip.
* **No IP addresses needed:** Completely HIPAA safe.
* **1 simple lookup:** Speaker sends `device_id` ➔ Your DB returns `DOCTOR` or `PATIENT`.
