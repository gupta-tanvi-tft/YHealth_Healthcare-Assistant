# Scalable Backend Architecture & Fleet Mapping Roadmap

> **The Definitive Engineering Blueprint for YHealth Multi-Role Smart Speaker Ecosystem**  
> Covers 3-tier database architecture, 1-to-many doctor/patient mapping, hardware provisioning lifecycle, zero-trust security, and cloud dynamic routing with complete architectural diagrams.

---

## 💡 Executive Summary (In Plain English)

As YHealth expands from a single-clinic prototype to hundreds of hospital wards and patient homes, the system must scale smoothly without requiring engineers to reflash hardware every time a speaker changes hands.

This roadmap achieves three core goals:
1. **Universal Hardware:** Every speaker off the assembly line has the exact same firmware. It can be a Doctor's Assistant or a Patient's Bedside Companion based entirely on cloud configuration.
2. **Flexible 1-to-Many Ownership:** A single doctor can own multiple speakers (e.g. Consultation Desk, Examination Room, OPD Cabin), while patients can have a speaker at their home bedside.
3. **Data Security & Privacy (HIPAA):** Patient records are strictly isolated, Wi-Fi passwords never touch the central cloud database, and offline audio feedback guides the user before cloud connectivity is established.

---

## 🏗️ Master System Architecture Diagram

```mermaid
flowchart TD
    subgraph HardwareLayer ["🔌 1. Physical Hardware Layer (ESP32-S3)"]
        MIC["ES7210 ADC Mic Array\n(16kHz 16-bit Mono PCM)"]
        SPK["ES8311 DAC Speaker\n(32KB/s Audio Stream)"]
        LED["WS2812 7-LED Ring\n(RMT 10MHz Driver)"]
        NVS[("Encrypted NVS Flash\n(Wi-Fi SSID & Password Only)")]
        SPIFFS["SPIFFS Flash Storage\n(Offline Audio: 'Wi-Fi Connected')"]
        WW["Local Wake-Word Engine\n('Hello Assistant' on Core 1)"]
    end

    subgraph ProvisioningLayer ["📲 2. Provisioning & Setup Channels"]
        BLE["Android MR App (BLE / Serial)"]
        AP["SoftAP Hotspot (192.168.4.1 Captive Portal)"]
        QR["Chassis QR Code (SPK-01)"]
    end

    subgraph NetworkTransport ["🌐 3. Network Transport"]
        ROUTER["Clinic / Home 2.4GHz Wi-Fi Router"]
        WS_PIPE["WebSocket Over TLS (WSS)\nwss://backend:8008/ws/live?device_id=SPK-01"]
    end

    subgraph BackendIngress ["🎙️ 4. Cloud Backend Relay (:8008)"]
        GATE["WebSocket Ingress Gateway"]
        AUTH["Zero-Trust Hardware Token Auth"]
        ROUTER_LOGIC{"Dynamic Role Router\n(Checks Mapping DB)"}
        REDIS[("Redis Cache\n(Rosters, Personas, Session State)")]
    end

    subgraph DatabaseTier ["🗄️ 5. Scalable Database Tier"]
        INV_DB[("Inventory DB\n(Asset Serials, MACs, Firmware)")]
        MAP_DB[("Mapping DB\n(1:N Doctor/Patient Room Bindings)")]
        USR_DB[("User DB\n(Doctors & Patients Profiles)")]
    end

    subgraph ExternalAPIs ["🏥 6. Hospital Cloud & AI Engines"]
        GEMINI["Google Gemini 3.1 Flash Live\n(Full-Duplex Bidi Audio)"]
        API1["API 1: Patient Roster\n(/agent/patients/{doc_id})"]
        API2["API 2: Patient Persona\n(/persona-hardware/{pat_id})"]
        DOC_CHAT["Doctor Persona API\n(/agent/doctor-chat/)"]
    end

    subgraph PresentationLayer ["💻 7. Operations & Dashboards"]
        DASHBOARD["React Fleet Web Dashboard (:5173)"]
        MR_PORTAL["MR Portal & Clinic Manager (:8010)"]
    end

    %% Connections
    QR -.->|Scan Serial| BLE
    BLE -->|Flash Wi-Fi| NVS
    AP -->|Captive Portal| NVS
    NVS --> ROUTER
    MIC --> WW
    WW --> WS_PIPE
    WS_PIPE --> GATE
    GATE --> AUTH
    AUTH --> ROUTER_LOGIC
    ROUTER_LOGIC <--> MAP_DB
    MAP_DB <--> USR_DB
    MAP_DB <--> INV_DB
    ROUTER_LOGIC -->|Doctor Role| DOC_CHAT
    ROUTER_LOGIC -->|Doctor Role| API1
    ROUTER_LOGIC -->|Patient / Tool Call| API2
    ROUTER_LOGIC <--> REDIS
    ROUTER_LOGIC <--> GEMINI
    GEMINI -->|Synthesized PCM| SPK
    MAP_DB --> DASHBOARD
    MAP_DB --> MR_PORTAL
```

---

## 🗄️ Part 1: The 3-Tier Scalable Database Architecture

To scale to thousands of speakers, data is split cleanly into three specialized databases:

```mermaid
erDiagram
    INVENTORY_DB ||--o| MAPPING_DB : "tracked by (device_id)"
    USER_DB ||--o{ MAPPING_DB : "assigned to (role_id)"

    INVENTORY_DB {
        string device_id PK "Unique Serial (SPK-01)"
        string mac_address UK "Factory Wi-Fi MAC"
        string hardware_rev "ESP32-S3-N16R8"
        date purchase_date "Date acquired"
        string firmware_version "v2.1.0"
        float cost "Hardware unit cost"
        string condition "Working / RMA / Retired"
        boolean is_assigned "True if currently mapped"
        date assigned_date "Date of active deployment"
    }

    MAPPING_DB {
        string id PK "Unique mapping UUID"
        string device_id FK "SPK-01 (Unique per active speaker)"
        string mac_address "A0:F2:62:E3:4C:70"
        string role "doctor OR patient"
        string role_id FK "Points to User DB (doc_999 or pat_101)"
        string location_label "Room 101 / Bedside"
        string wifi_ssid "Clinic or Home Network Name"
        string status "online / standby / offline"
        timestamp last_seen_at "Last heartbeat time"
    }

    USER_DB {
        string role_id PK "MongoDB 24-Hex ID (doc_999 / pat_101)"
        string name "Dr. Brij Mohan Makkar / Sarah Connor"
        string phone "+91-9876543210"
        string email "user@domain.com"
        string role "doctor OR patient"
        integer tokens_consumed "Total Gemini tokens billed"
    }
```

---

### 1. Inventory DB (Asset & Hardware Warehouse)
Tracks the physical life cycle of the hardware from unboxing to retirement.

| Field | Type | Purpose | Example |
| :--- | :--- | :--- | :--- |
| `device_id` (PK) | String | Official serial label (printed on chassis QR) | `"SPK-00104"` |
| `mac_address` (UK)| String | Factory Wi-Fi MAC address | `"A0:F2:62:E3:4C:70"` |
| `hardware_rev` | String | Microcontroller variant & RAM/Flash size | `"ESP32-S3-WROOM-1-N16R8"` |
| `purchase_date` | Date | Batch procurement date | `2026-10-15` |
| `firmware_version`| String| Version currently flashed on the chip | `"v2.4.1"` |
| `cost` | Float | Unit production/procurement cost | `\$45.00` |
| `condition` | Enum | Physical health (`Working`, `Defective`, `RMA`) | `"Working"` |
| `is_assigned` | Boolean | Warehouse status (`true` if deployed) | `true` |
| `assigned_date` | Date | Date handed over to clinic or patient | `2026-11-01` |

---

### 2. User DB (People & Clinical Identities)
Stores user profiles. **Notice:** It contains **NO** speaker device IDs. A user is just a person; physical assignments belong in the Mapping DB.

| Field | Type | Purpose | Example |
| :--- | :--- | :--- | :--- |
| `role_id` (PK) | String | MongoDB 24-character hexadecimal ObjectId | `"6789ebb61a093d60fa691c39"` |
| `name` | String | Full name of Doctor or Patient | `"Dr. Brij Mohan Makkar"` |
| `phone` | String | Contact phone number | `"+91-9876543210"` |
| `email` | String | Contact email address | `"dr.makkar@clinic.com"` |
| `role` | Enum | User role (`doctor` or `patient`) | `"doctor"` |
| `tokens_consumed`| Integer| Total Gemini Live tokens used for billing | `42,150` |

---

### 3. Mapping DB (The Bridge & Room Registry)
Connects physical hardware to human roles. This is the **single source of truth** for live routing.

| Field | Type | Purpose | Example |
| :--- | :--- | :--- | :--- |
| `id` (PK) | String | Unique mapping record UUID | `"map-uuid-987"` |
| `device_id` (FK) | String | Speaker serial ID (Unique: 1 active place at a time)| `"SPK-01"` |
| `mac_address` | String | Hardware MAC used for instant WebSocket matching | `"A0:F2:62:E3:4C:70"` |
| `role` | Enum | Role flag (`doctor` or `patient`) | `"doctor"` |
| `role_id` (FK) | String | Points to `role_id` in User DB (Foreign Key) | `"6789ebb61a093d60fa691c39"` |
| `location_label` | String | Clinic room or home location name | `"Consultation Room 1"` |
| `wifi_ssid` | String | Active Wi-Fi network name (diagnostics) | `"Makkar-Clinic-5G"` |
| `status` | Enum | Real-time status (`online`, `standby`, `offline`) | `"online"` |
| `last_seen_at` | Timestamp | Timestamp of most recent network heartbeat | `"2026-11-23T10:00:00Z"` |

> 🔒 **Critical Security Rule (Wi-Fi Passwords):**  
> Notice that **NO Wi-Fi password** is stored in the Mapping DB. Wi-Fi passwords are stored **strictly inside the physical speaker's encrypted on-device flash (NVS)**. Keeping passwords out of the cloud database guarantees 100% HIPAA and ISO 27001 compliance.
>
> 📶 **Diagnostic Rule (Signal Strength):**  
> We track `wifi_ssid` (network name) so IT knows which router the speaker joined, while omitting technical RSSI decibel numbers to keep database writes clean and lightweight.

---

## 🏢 Part 2: 1-to-Many Relationship Architecture Diagram

A single doctor can be assigned **multiple speakers across multiple rooms**.

```mermaid
classDiagram
    direction LR

    class User_DB {
        +role_id PK "doc_999"
        +name "Dr. Brij Mohan Makkar"
        +role "doctor"
        +phone "+91-9876543210"
    }

    class Mapping_Speaker_1 {
        +device_id "SPK-01"
        +role_id "doc_999" (FK)
        +location_label "Consultation Desk 1"
        +status "online"
    }

    class Mapping_Speaker_2 {
        +device_id "SPK-02"
        +role_id "doc_999" (FK)
        +location_label "OPD Cabin 2 (Exam Room)"
        +status "standby"
    }

    class Mapping_Speaker_3 {
        +device_id "SPK-03"
        +role_id "doc_999" (FK)
        +location_label "VIP Ward Cabin"
        +status "offline"
    }

    User_DB "1" --> "*" Mapping_Speaker_1 : owns
    User_DB "1" --> "*" Mapping_Speaker_2 : owns
    User_DB "1" --> "*" Mapping_Speaker_3 : owns
```

### Visual Database Record Mapping:

```text
User DB (1 Record)                  Mapping DB (Many Records)
┌───────────────────────┐           ┌───────────┬─────────┬──────────────────────────┬─────────┐
│ role_id (Primary Key) │           │ device_id │ role_id │ location_label           │ status  │
├───────────────────────┤           ├───────────┼─────────┼──────────────────────────┼─────────┤
│ "doc_999" (Dr. Makkar)├───┬───────► "SPK-01"   │ doc_999 │ "Consultation Desk 1"    │ online  │
│                       │   ├───┬───► "SPK-02"   │ doc_999 │ "OPD Cabin 2 (Exam Room)"│ standby │
│                       │   │   └───► "SPK-03"   │ doc_999 │ "VIP Ward Cabin"         │ offline │
├───────────────────────┤   │       ├───────────┼─────────┼──────────────────────────┼─────────┤
│ "pat_101" (Sarah C.)  ├───┼───────► "SPK-04"   │ pat_101 │ "Bedside Table"          │ online  │
└───────────────────────┘   └──────────────────────────────────────────────────────────────────┘
```

---

## 🚦 Part 3: Hardware State Machine & Lifecycle Diagram

The physical speaker transitions smoothly between states with local audio announcements and colored LED feedback:

```mermaid
stateDiagram-v2
    [*] --> POWER_OFF
    POWER_OFF --> BOOTING: Power Applied via USB-C (5V 2A)

    BOOTING --> CHECK_NVS: Read NVS Flash
    CHECK_NVS --> PROVISIONING: No Wi-Fi Credentials Found
    CHECK_NVS --> CONNECTING_WIFI: Valid SSID & Password Present

    state PROVISIONING {
        [*] --> SOFT_AP: Launch SoftAP (YHealth-Setup-XXXX)
        SOFT_AP --> BLE_LISTEN: Listen for Android App over BLE
        BLE_LISTEN --> WRITE_NVS: MR enters Wi-Fi & Flashes
        WRITE_NVS --> [*]
    }
    PROVISIONING --> CONNECTING_WIFI: Credentials Saved to NVS

    CONNECTING_WIFI --> LOCAL_ANNOUNCEMENT: IP Obtained via DHCP
    state LOCAL_ANNOUNCEMENT {
        [*] --> PLAY_OFFLINE_AUDIO: Play 'Wi-Fi Connected' from SPIFFS
        PLAY_OFFLINE_AUDIO --> SOLID_GREEN_LED: Flash LED Green for 1s
    }

    LOCAL_ANNOUNCEMENT --> STANDBY_MODE: Ready for Speech
    
    state STANDBY_MODE {
        [*] --> LOCAL_VAD: Listen locally on Core 1
        LOCAL_VAD --> NO_TOKEN_COST: 0 Gemini Tokens Consumed
        NO_TOKEN_COST --> BREATHING_GREEN: Gentle LED pulse
    }

    STANDBY_MODE --> ONLINE_STREAMING: Wake-Word Detected ('Hello Assistant')
    
    state ONLINE_STREAMING {
        [*] --> OPEN_WS: Open WebSocket to :8008
        OPEN_WS --> STREAM_PCM: Stream 16kHz PCM Audio
        STREAM_PCM --> PINK_LED: LED turns Pink (Listening)
        PINK_LED --> THINKING: Silence Detected (800ms)
        THINKING --> SPEAKING: AI Audio Arrives (Teal Blue LED)
    }

    ONLINE_STREAMING --> STANDBY_MODE: 2 Minutes Inactivity / Doctor Says 'Goodbye'
    CONNECTING_WIFI --> ERROR_STATE: Wrong Password / Router Down (Red LED)
    ERROR_STATE --> PROVISIONING: 3 Failed Retries
```

---

## 🔄 Part 4: Doctor vs Patient Dynamic Routing Flowchart

```mermaid
flowchart TD
    WS_CONNECT["Smart Speaker Boots & Connects\nwss://backend:8008/ws/live?device_id=SPK-01"] --> MAP_QUERY{"Query Mapping DB by device_id\n(Who owns this speaker?)"}
    
    MAP_QUERY -->|role == 'doctor'| DOC_BRANCH["🩺 DOCTOR BRANCH"]
    MAP_QUERY -->|role == 'patient'| PAT_BRANCH["🏠 PATIENT BRANCH"]

    subgraph DoctorFlow ["🩺 Doctor Consultation Pipeline"]
        DOC_BRANCH --> D_FETCH_DOC["1. Fetch Doctor Persona (/agent/doctor-chat/)\n- Specialty, clinic name, style"]
        D_FETCH_DOC --> D_WARM_API1["2. Call API 1: Doctor's Patient Roster\n(/agent/patients/{doc_id})\n- Pre-warms 25+ patient names into RAM/Redis"]
        D_WARM_API1 --> D_ATTACH_TOOLS["3. Attach Tools: [load_patient_record, add_clinical_note]\n- Enables Gemini to query patient records"]
        D_ATTACH_TOOLS --> D_WAIT["4. Doctor says: 'Check on John Doe'\n- Tool triggers API 2 (/persona-hardware/{pat_id})\n- Gemini speaks clinical summary"]
    end

    subgraph PatientFlow ["🏠 Patient Bedside Health Companion Pipeline"]
        PAT_BRANCH --> P_FETCH_API2["1. Direct Fetch API 2: Patient Persona\n(/persona-hardware/{patient_id})\n- Skips Doctor Persona\n- Skips API 1 Roster completely"]
        P_FETCH_API2 --> P_CLEAN["2. Sanitize & Slice Medical Payload\n(slice_patient_persona)\n- Strips raw JSON, URLs, tokens"]
        P_CLEAN --> P_ISOLATE_TOOLS["3. Strip Doctor Tools (tools = [])\n- Strict HIPAA isolation\n- Patient cannot search other patients"]
        P_ISOLATE_TOOLS --> P_PROMPT["4. Personalized Bedside Companion Prompt:\n- Greet warmly by first name\n- Limit speech to 1-2 sentences\n- Help log vitals (sugar, BP)\n- Remind about prescribed pills"]
    end

    DoctorFlow --> GEMINI_SESSION["Active Gemini 3.1 Flash Live Session"]
    PatientFlow --> GEMINI_SESSION
    GEMINI_SESSION <-->|Bidirectional Audio Streaming| ESP32["Physical Speaker (16kHz PCM Output)"]
```

---

## 📱 Part 5: Medical Representative (MR) Operational Sequence Diagram

```mermaid
sequenceDiagram
    autonumber
    actor MR as Medical Representative
    participant App as Android MR App / Portal
    participant Cloud as Cloud Mapping & Inventory DB
    participant SPK as ESP32 Smart Speaker

    rect rgb(240, 248, 255)
    Note over MR,SPK: Phase 1: Physical Unboxing & QR Scanning
    MR->>SPK: Unboxes brand-new speaker at Dr. Makkar's clinic
    MR->>App: Opens App & scans QR code on speaker chassis (SPK-01)
    App->>Cloud: Validates SPK-01 exists in Inventory DB
    Cloud-->>App: Confirmed (Status: In Stock, Firmware: v2.4.1)
    end

    rect rgb(255, 250, 240)
    Note over MR,Cloud: Phase 2: Role & Room Assignment
    MR->>App: Selects Role: "Doctor", Doctor: "Dr. Brij Mohan Makkar"
    MR->>App: Enters Location: "Consultation Desk 1"
    App->>Cloud: Writes mapping to Mapping DB (device_id: SPK-01, role: doctor)
    Cloud-->>App: Mapping saved successfully!
    end

    rect rgb(240, 255, 240)
    Note over MR,SPK: Phase 3: Zero-Wire Wi-Fi Flashing
    MR->>App: Enters clinic Wi-Fi details (SSID: Makkar-Clinic-5G, Password)
    App->>SPK: Sends credentials over Bluetooth Low Energy (BLE)
    SPK->>SPK: Writes Wi-Fi into encrypted NVS Flash
    SPK->>SPK: Connects to clinic Wi-Fi router
    SPK-->>MR: Local Audio: "Wi-Fi Connected" + Solid Green LED
    end

    rect rgb(250, 240, 255)
    Note over SPK,Cloud: Phase 4: Dynamic Ingress & Verification
    SPK->>Cloud: Opens WebSocket (wss://.../ws/live?device_id=SPK-01)
    Cloud->>Cloud: Checks Mapping DB: SPK-01 -> Dr. Makkar (Desk 1)
    Cloud->>SPK: Streams Doctor Co-Pilot session
    Cloud-->>App: Dashboard instantly shows: "SPK-01 Online in Desk 1!"
    end
```

---

## 🛑 Part 6: The 6 Critical Roadblocks & Verified Solutions

| # | Potential Roadblock | Impact | Verified Engineering Solution |
|---|---|---|---|
| **1** | **Wi-Fi Password Exposure** | High (Security / HIPAA) | **Never store passwords in cloud DB.** Passwords live only in encrypted hardware NVS on the physical chip. |
| **2** | **Device Spoofing** | High (Security) | During manufacturing, generate a unique **Hardware Secret Token** in Inventory DB. The speaker sends this token in WebSocket headers for zero-trust authorization. |
| **3** | **Data Bleed on Reassignment** | High (Privacy) | When a speaker is reassigned from Patient A to Patient B in the MR Portal, send an immediate cache purge signal to **Redis** to delete `session:{device_id}`. |
| **4** | **Outdated Firmware Bugs** | Medium (Fleet Health) | On WebSocket handshake, compare the speaker's firmware version against Inventory DB. If outdated, trigger a background Over-The-Air (OTA) firmware update. |
| **5** | **Standby AI Token Drain** | Medium (Financial) | The WebSocket session stays suspended during Standby. Gemini Live streaming only activates after on-device wake-word detection. |
| **6** | **Network Flapping Alerts** | Low (Operational) | If clinic Wi-Fi drops for 2 seconds, do not immediately alert IT. Use a **30-second heartbeat grace period** before marking status as `offline`. |

---

## 📋 Summary Checklist for Execution

1. **Databases:**
   * ✅ Inventory DB tracks hardware assets, serial numbers, and firmware versions.
   * ✅ User DB holds pure identity (names, phones, emails, token billing).
   * ✅ Mapping DB connects speakers to users (supports multiple rooms per doctor).
   * ✅ Wi-Fi passwords remain 100% on physical devices (zero cloud exposure).
2. **Hardware:**
   * ✅ SoftAP / Android BLE provisioning writes Wi-Fi into NVS.
   * ✅ Local SPIFFS audio announcement gives instant offline feedback.
   * ✅ On-device wake-word ensures zero cloud token drain in Standby.
3. **Backend:**
   * ✅ Universal WebSocket ingress (`/ws/live?device_id=...`).
   * ✅ Mapping DB drives dynamic Doctor vs Patient pipeline selection.
   * ✅ Strict HIPAA tool isolation (`tools = []`) for patients.
