# YHealth Project Conversation & Architecture Decisions Log

> **Purpose:** Living record of all user discussions, architectural audits, security/HIPAA evaluations, database designs, and hardware/backend roadmaps for the YHealth Healthcare Assistant project.
> **Last Updated:** 2026-11-23

---

## Table of Contents
1. [Session 1: Project Splitting & Isolated Workspaces](#1-project-splitting--isolated-workspaces)
2. [Session 2: 3-Database Architecture & Fleet Mapping](#2-3-database-architecture--fleet-mapping)
3. [Session 3: 1-to-Many Doctor Relationship & Mapping DB Optimization](#3-1-to-many-doctor-relationship--mapping-db-optimization)
4. [Session 4: HIPAA Compliance, Wi-Fi Credentials & IP Address Analysis](#4-hipaa-compliance-wi-fi-credentials--ip-address-analysis)
5. [Session 5: Hardcoded Wi-Fi Audit & Hardware Firmware Trace](#5-hardcoded-wi-fi-audit--hardware-firmware-trace)
6. [Core Technical Documents Index](#6-core-technical-documents-index)

---

## 1. Project Splitting & Isolated Workspaces
* **Date:** 2026-11-20
* **Goal:** Separate the unified codebase into clean, independent environments so doctor and patient development never conflict.
* **Key Decisions & Actions Taken:**
  * Created complete, isolated clone for Patient Companion: `C:\Users\tanvi-admin\Downloads\patient_version` (664.63 MB).
  * Created complete, isolated clone for Doctor Co-Pilot: `C:\Users\tanvi-admin\Downloads\doctor_version` (664.65 MB).
  * Kept `C:\Users\tanvi-admin\Downloads\YHealth_Healthcare-Assistant` as the master development hub.
  * Generated 1-click startup automation: `run_all_servers.bat` and `start_dashboard.bat`.

---

## 2. 3-Database Architecture & Fleet Mapping
* **Date:** 2026-11-21
* **Goal:** Design a scalable backend to manage thousands of smart speakers dynamically without hardcoded role IDs.
* **User Proposed Entities:**
  1. `Inventory DB`: Hardware serial numbers, MAC addresses, purchase dates, firmware version, condition, assigned flag.
  2. `Mapping DB`: Linking Device ID, MAC, Role (Doctor/Patient), Role ID (`DOC-404`/`PAT-101`), Wi-Fi SSID, Password, Device Status.
  3. `User DB`: User names, phone numbers, roles, emails, token consumption.
* **Architectural Findings & Gaps Identified:**
  * Hardcoded doctor IDs in `speaker-backend/server.py` (`"DOC-404"`) must be replaced by dynamic route resolution via `device_id`.
  * Plaintext Wi-Fi passwords must be purged from database schemas.
  * Zero-Trust Provisioning Tokens (`auth_token`) added for mutual TLS and hardware identity verification.

---

## 3. 1-to-Many Doctor Relationship & Mapping DB Optimization
* **Date:** 2026-11-22
* **Question Asked:** *“If the User DB has a single field `assigned_speaker_device_id`, a doctor can only have 1 speaker. How do we support 1 doctor having speakers in multiple clinic rooms? What needs to be removed from Mapping DB?”*
* **Decisions & Schema Fixes:**
  * **Removed from User DB:** `assigned_speaker_device_id`. A user shouldn't point to a single hardware speaker.
  * **Removed from Mapping DB:** `wifi_password` (security hazard) and `wifi_rssi` (transient noise, not database state).
  * **Added to Mapping DB:** `room_or_bed_label` (e.g. `"Consultation Room 1"`, `"ICU Bed 4"`).
  * **Relationship Established:** **1-to-Many** from Doctor/User to Mapping DB. One doctor can own 5 rows in the Mapping DB, each corresponding to a different speaker in a different room.

---

## 4. HIPAA Compliance, Wi-Fi Credentials & IP Address Analysis
* **Date:** 2026-11-23
* **Question Asked:** *“wifi cred and ip needs to be stpored? what abou hippa?”*
* **Analysis & Guidelines:**
  * **Wi-Fi Passwords:** **STRICTLY NO.** Storing hospital Wi-Fi passwords in cloud databases violates HIPAA Security Rule § 164.312 (Technical Safeguards) and creates severe network intrusion vulnerabilities. Wi-Fi passwords must remain strictly in local hardware flash (NVS).
  * **IP Addresses:** Under **HIPAA Safe Harbor (§ 164.514(b)(2))**, IP addresses are one of the **18 protected direct identifiers**.
    * Linking an IP address directly to patient medical records turns the IP into electronic Protected Health Information (ePHI).
    * Private Local IPs (`192.168.x.x`) do not cross the public internet, but cloud databases have no functional need to store them.
    * Decision: **Omit IP addresses from the cloud database.** Server connection logs can retain transient socket IPs for rate limiting without storing them in patient records.
  * **Wi-Fi SSID (Name):** Safe and optional. Public broadcast information; useful for remote fleet debugging without violating HIPAA.

---

## 5. Hardcoded Wi-Fi Audit & Hardware Firmware Trace
* **Date:** 2026-11-23
* **Question Asked:** *“is wifi stored hardcoded? where?”*
* **Codebase Audit Results:**
  1. **Source Code Header:** `hardware/main/wifi_driver/wifi_connect.h` (Lines 20–25)
     * Hardcoded `CLINIC_WIFI_SSID` = `"TFTus-WiFi"`
     * Hardcoded `CLINIC_WIFI_PASSWORD` = `"TFTus@123#$"`
  2. **Build Configuration:** `hardware/sdkconfig` (Lines 601–604)
     * Hardcoded `CONFIG_ASSISTANT_WIFI_SSID` = `"iPhone"`
     * Hardcoded `CONFIG_ASSISTANT_WIFI_PASSWORD` = `"12348741"`
  3. **Runtime Execution Logic:** In `hardware/main/wifi_driver/wifi_connect.c`:
     * Priority 1: Reads dynamic credentials from ESP32 NVS Flash (`storage` namespace).
     * Priority 2: If NVS is empty, falls back to hardcoded macros.
     * Priority 3: If connection fails, launches SoftAP Captive Portal.
  4. **Production Recommendation:** Strip hardcoded credentials to empty strings for commercial distribution; enforce initial setup via Android App / Captive Portal.

---

## 6. Dynamic Fleet Scaling & Role Agnostic Implementation Blueprint
* **Date:** 2026-11-23
* **Problem Addressed:** Eliminating the "Hard Truth" where doctor ID `DOC-404` was hardcoded globally across backend and hardware.
* **Architecture Shift:**
  * **Hardware Agnostic Connection:** ESP32 now connects exclusively using its factory device ID: `GET /ws/device/{device_id}`. It has no hardcoded knowledge of whether it is serving a doctor or a patient.
  * **Dynamic Backend Resolution:** Backend queries `device_mappings` table on WebSocket handshake:
    * If `Role == 'HCP'`: Fetches doctor persona, loads patient roster via API 1, activates conversational tools (`switch_patient`, `soap_note`).
    * If `Role == 'PATIENT'`: Fetches patient health summary via API 2, activates empathetic health companion & medication reminder prompts.
  * **Decoupled Wi-Fi Provisioning:** Wi-Fi credentials stay strictly inside local ESP32 NVS flash, provisioned via Android / SoftAP portal.
* **New Dedicated Scaling Document Created:** 📄 [CHANGES_FOR_SCALING.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/CHANGES_FOR_SCALING.md)
* **Complete API Contract Created:** 📄 [FLEET_AND_CLINICAL_API_SPECIFICATIONS.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/FLEET_AND_CLINICAL_API_SPECIFICATIONS.md)

---

## 7. Core Technical Documents Index

All deep architectural guides are maintained in the `documentation/` folder:

* 📑 [MASTER_CODE_CHANGES_AND_ARCHITECTURE_DOCUMENT.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/MASTER_CODE_CHANGES_AND_ARCHITECTURE_DOCUMENT.md) — **(New & Complete Audit)** Line-by-line technical record of every code change made across Dashboard, Hardware, and Backend.
* 🛡️ [COMPLIANCE_AND_EXECUTION_LEDGER.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/COMPLIANCE_AND_EXECUTION_LEDGER.md) — Live audit verification matrix tracked by `sentinel-architect`.
* 📘 [API_REQUIREMENTS_AND_EXECUTION_LOGIC.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/API_REQUIREMENTS_AND_EXECUTION_LOGIC.md) — Definitive integration document detailing all 5 APIs, data payloads, and full execution logic from boot to live session.
* 📄 [SIMPLE_API_REQUIREMENTS_FOR_DB_TEAM.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/SIMPLE_API_REQUIREMENTS_FOR_DB_TEAM.md) — 1-page plain English guide for the Database Team explaining the core endpoints.
* 📕 [CHANGES_FOR_SCALING.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/CHANGES_FOR_SCALING.md) — Complete code & logic transformation guide for dynamic role assignment, multi-tenant fleet database, and dynamic Wi-Fi.

* 📘 [SCALABLE_BACKEND_AND_FLEET_MAPPING_ROADMAP.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/SCALABLE_BACKEND_AND_FLEET_MAPPING_ROADMAP.md) — 7-tier fleet scaling roadmap, database schemas, and state machines.
* 📗 [ROLE_BASED_ARCHITECTURE_AND_SWITCHING_GUIDE.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/ROLE_BASED_ARCHITECTURE_AND_SWITCHING_GUIDE.md) — Exact line-by-line guide for removing hardcoded `DOC-404`.
* 📙 [HARDWARE_DEEP_DIVE_TECHNICAL_DOCUMENTATION.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/HARDWARE_DEEP_DIVE_TECHNICAL_DOCUMENTATION.md) — ESP32-S3 firmware architecture, audio codec drivers, and RingBuffer streaming.
* 📋 [CONVERSATION_AND_DECISIONS_MASTER_DOC.md](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/documentation/CONVERSATION_AND_DECISIONS_MASTER_DOC.md) — Living record of discussions and architectural decisions.
