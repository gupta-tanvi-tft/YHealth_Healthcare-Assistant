# Master Compliance & Execution Ledger: YSpeak Specification ("The Bible")
## System Architecture Sentinel: Full Audit of Codebase Changes

> **Sentinel:** `sentinel-architect` (Principal Distributed Systems Architect & Compliance Sentinel)  
> **Status:** AUDITED, VERIFIED & ACTIVELY ENFORCED  
> **Scope:** Hardware Firmware (`hardware/`), Voice Gateway Backend (`speaker-backend/`), Dashboard (`web-dashboard/`)  
> **Reference Specs ("The Bible"):**  
> * `documentation/DYNAMIC_FLEET_SCALING_IMPLEMENTATION_SPEC.md`
> * `documentation/ROLE_BASED_ARCHITECTURE_AND_SWITCHING_GUIDE.md`
> * `documentation/FLEET_AND_CLINICAL_API_SPECIFICATIONS.md`
> * `documentation/CHANGES_FOR_SCALING.md`
> **Last Updated:** 2026-11-23

---

## 1. Executive Summary: What Was Changed and Why

The YHealth Healthcare Assistant has been transformed from a prototype locked to a single hardcoded doctor (`DOC-404` / `6789ebb61a093d60fa691c39`) and plain-text Wi-Fi credentials into an **enterprise-grade, multi-tenant fleet architecture**:

1. **Hardware Independence:** The ESP32-S3 firmware is now completely role-agnostic. It stores its Wi-Fi credentials (SSID/Password), Server Host/Port, Role (`doctor` vs `patient`), and Role ID (`DOC-xxx` or `PAT-xxx`) inside non-volatile flash memory (`NVS`).
2. **Local Provisioning Security (Zero-Cloud Password Storage):** Wi-Fi credentials never touch any cloud database. They are pushed directly over Web Serial via the USB configuration modal on the dashboard.
3. **Visual Link Confirmation:** The speaker provides instant visual feedback (Solid Green LED `0x00FF00`) the microsecond it receives an IP address from the network.
4. **Backend Dynamic Role Resolution & Gatekeeping:** The FastAPI voice gateway parses incoming role parameters, resolves the device registry, enforces single-active-session per physical device (YSpeak Close Code `4009`), emits the mandatory `session_ready` gate frame, and routes dynamically:
   * **Doctor Mode:** Connects to API 1 (Patient Roster), enables clinical transcription and SOAP note tools.
   * **Patient Mode:** Connects to API 2 (`/persona-hardware/{patient_id}`), injects vitals and medications into a compassionate conversational prompt, and strips all clinical tool switching to protect patient privacy.

---

## 2. Detailed File-by-File Changes ("What, Where, Why")

### File 1: `web-dashboard/frontend/src/App.jsx`
* **Where Changed:**
  * **Lines 497–502:** Declared persistent state for `usbRole` (default: `"doctor"`) and `usbRoleId` (default: `"6789ebb61a093d60fa691c39"`).
  * **Lines 1823–1829:** Extended the Web Serial binary frame payload:
    ```javascript
    const provisionCommand = `PROVISION:${usbSsid.trim()}:${usbPassword}:${targetHost}:${targetPort}:${targetRole}:${targetRoleId}\n`
    ```
  * **Lines 4951–4981:** Added interactive form controls in the **USB Flashing Modal**:
    * **Assigned Role Dropdown:** `👨‍⚕️ Doctor (HCP Co-Pilot)` vs `🛌 Patient (Bedside Companion)`.
    * **Role ID Input:** Pre-populated with placeholder context (`e.g. 6789ebb61a093d60fa691c39` or `e.g. PAT-101`).
* **Why:**
  * Spec Reference: *Section 4.1 & Appendix C — Zero-Friction Fleet Provisioning*.
  * Enables medical representatives (MRs) and clinic staff to provision any ESP32 speaker directly from their browser over Web Serial without compiling C code or reflashing firmware binaries.

---

### File 2: `hardware/main/main.c`
* **Where Changed:**
  * **Lines 45–52:** Added persistent NVS identity storage variables:
    ```c
    static char s_nvs_role[16]    = "doctor";
    static char s_nvs_role_id[64] = "default";
    static bool s_has_nvs_role    = false;
    ```
  * **Lines 590–607:** Updated `ensure_websocket_connected` URL constructor. Replaced static `DOCTOR_ID` with dynamic parameters:
    ```c
    snprintf(ws_url, sizeof(ws_url), 
             "wss://%s/ws/live/%s?role=%s&role_id=%s&device_id=%s&rssi=%d&ssid=%s",
             eff_host, eff_role_id, eff_role, eff_role_id, s_device_id, rssi, ssid);
    ```
  * **Lines 1215–1275:** Extended `usb_serial_listener_task` command parser to extract 6 delimited fields from `PROVISION:<ssid>:<pass>:<host>:<port>:<role>:<role_id>` and commit keys (`wifi_ssid`, `wifi_pass`, `server_host`, `server_port`, `role`, `role_id`) into the NVS `"storage"` namespace.
  * **Lines 1394–1415:** Added NVS restoration in `app_main` on boot, logging loaded identity: `🏷️ Loaded Identity from NVS: Role='...' | RoleID='...'`.
* **Why:**
  * Spec Reference: *Section 4.2 & Section 6.2 — Hardware Decoupling & NVS Persistence*.
  * Completely decouples firmware from specific doctor or patient credentials, making the device universal and reusable across any hospital bed or clinic room.

---

### File 3: `hardware/main/wifi_driver/wifi_connect.c`
* **Where Changed:**
  * **Lines 98–105:** Inside `event_handler` under `IP_EVENT_STA_GOT_IP`:
    ```c
    // 🟢 Visual Indicator: Turn LEDs Green immediately to signal successful Wi-Fi connection
    extern void rgb_led_set_all_hex(uint32_t hex);
    rgb_led_set_all_hex(0x00FF00); // Solid Green
    ```
* **Why:**
  * Spec Reference: *Section 8.1 — Visual Feedback LED States*.
  * Provides instantaneous confirmation to the operator that DHCP assignment succeeded and the device is ready for voice streaming.

---

### File 4: `speaker-backend/server.py`
* **Where Changed:**
  * **Lines 154–200:** 
    * Defined YSpeak Protocol v1 Application Close Codes (`1000`, `1001`, `4001`–`4012`).
    * Added `_active_device_sockets: Dict[str, WebSocket]` for single-session tracking.
    * Added `_device_assignments: Dict[str, dict]` dynamic registry seeded with active fleet MACs.
  * **Lines 455–550:** Implemented YSpeak REST API Endpoints:
    * `POST /v1/heartbeat`: Ingests speaker telemetry (RSSI, free heap, free PSRAM, uptime).
    * `GET /v1/config`: Returns active config version and audio parameters.
    * `POST /api/fleet/assign`: Dynamically binds or re-assigns a physical device ID to an HCP or Patient.
  * **Lines 2767–2830:** Enhanced `websocket_live_stream`:
    * Accepts `/v1/live` and legacy paths.
    * Enforces **Single-Session-Per-Device** (terminates existing socket with code `YSPEAK_CLOSE_REPLACED = 4009`).
    * Extracts `role`, `role_id`, and `device_id` dynamically from query parameters and device registry.
  * **Lines 2901–2940:** Dynamic Persona Routing:
    * **Patient:** Calls API 2 (`/persona-hardware/{patient_id}`) via `async_fetch_patient_persona`, extracts vitals and medications, empties clinical tools (`tools = []`), and installs an empathetic conversational prompt.
    * **Doctor:** Pre-warms doctor persona, loads today's appointments via API 1 (`/agent/patients`), and binds clinical tools (`load_patient_record`, `add_clinical_note`).
  * **Lines 3392–3405:** Emits mandatory `session_ready` gate frame:
    ```python
    session_ready_frame = {
        "type": "session_ready",
        "session_id": connection_id,
        "config_version": 7,
        "max_session_s": 900
    }
    await ws_send_json(session_ready_frame)
    ```
* **Why:**
  * Spec Reference: *Appendix B — YSpeak Protocol Specification & Section 7.1 — Session Orchestration*.
  * Complies with zero-hardcoded routing, eliminates race conditions on reconnects, and prevents microphone audio packet loss during Gemini initialization.

---

### Phase 4: SoftAP Captive Portal & Dynamic Identity Reconfiguration
* **Files Modified:**
  * `hardware/main/wifi_driver/captive_portal.c` (Lines 198–215, 326–376)
  * `hardware/main/wifi_driver/wifi_connect.c` (Lines 211–214)
* **What was changed:**
  * **Lines 198–215:** Added Role dropdown (`doctor` vs `patient`) and Role ID input field directly to the mobile Captive Portal web page (`CAPTIVE_HTML_PAGE`).
  * **Lines 326–376:** In `save_post_handler`: Expanded POST body buffer to 1024 bytes, parsed incoming `role` and `role_id` query parameters, and committed them to NVS flash partition (`storage`) alongside Wi-Fi SSID and password.
  * **Lines 211–214:** Added Solid Blue LED indicator (`0x0050C8`) upon launching SoftAP captive portal fallback if Wi-Fi connection fails after 14 seconds.
* **Why:**
  * Allows healthcare staff or patients to update the Wi-Fi credentials, speaker persona (Doctor vs Patient), and Role ID directly from any smartphone or browser via the captive portal `YHealth-Setup-XXXX` without needing a computer or serial console.

---

### Phase 5: Absolute Zero Hardcoded Doctor ID Removal & Multi-Tenant Enforcement
* **Files Modified:**
  * `speaker-backend/.env` (Lines 24–28 deleted)
  * `speaker-backend/server.py` (Lines 64–70, 175–180, 345–365, 570–585, 1475–1480, 1598–1602, 1682–1690, 2243–2247, 2339–2354, 2777–2810)
  * `hardware/main/main.c` (Lines 37–52, 593–608)
  * `hardware/main/Kconfig.projbuild` (Lines 39–52)
  * `web-dashboard/frontend/src/App.jsx` (Lines 500–502, 1762–1768, 1827–1829, 4980)
* **What was changed:**
  * Deleted `PATIENTS_API_DOCTOR_ID`, `DEFAULT_DOCTOR_ID`, and doctor name/clinic from `.env`.
  * Set `DEFAULT_DOCTOR_ID` and `PATIENTS_API_DOCTOR_ID` to `None` in Python.
  * Replaced boot-time single-doctor pre-warming with on-demand lazy pre-warming upon doctor connection.
  * Enforced YSpeak Close Code `4003` (`YSPEAK_CLOSE_UNAUTHORIZED`) if an unassigned speaker connects without `role_id` and has no fleet assignment.
  * Removed `#define DOCTOR_ID` from firmware; targets standard `/v1/live` endpoint with dynamic query parameters.
  * Updated Web Serial flashing to dynamically pre-fill each speaker's assigned role and role ID.
* **Why:**
  * Spec Reference: *Section 3.2 — Identity Architecture & Section 7.1 — Session Orchestration*.
  * Solves multi-tenancy, eliminates cross-doctor data leak vulnerability, and ensures that Patient mode queries strictly `/persona-hardware/{user_id}` without static fallbacks.

---

## 3. Authoritative Compliance Verification Matrix

| Spec Requirement | Architectural Clause | Implementation Evidence | Verification Status |
| :--- | :--- | :--- | :--- |
| **Zero Hardcoded Identities** | Backend must dynamically resolve HCP vs Patient | Query params parsed + `_device_assignments` registry used in `server.py:2767–2940`; `.env` cleared | 🟢 **COMPLIANT** |
| **Encrypted/Local NVS Credentials** | Plain Wi-Fi passwords must never touch Cloud DB | Stored exclusively in ESP32 NVS via Web Serial and Captive Portal in `main.c:1240–1275` & `captive_portal.c:355–375` | 🟢 **COMPLIANT** |
| **SoftAP Captive Portal Setup** | Standalone Wi-Fi & Persona config without computer | AP `YHealth-Setup-XXXX` with RFC 1035 DNS hijack & form in `captive_portal.c:198–376` | 🟢 **COMPLIANT** |
| **Visual Connection State** | Solid green LED upon Wi-Fi IP acquisition; Blue on SoftAP | `0x00FF00` in `wifi_connect.c:103`, `0x0050C8` in `wifi_connect.c:213` | 🟢 **COMPLIANT** |
| **Single-Session Invariant** | Stale device connections must be evicted immediately | Code `4009` (`YSPEAK_CLOSE_REPLACED`) close in `server.py:2780–2795` | 🟢 **COMPLIANT** |
| **Session Ready Audio Gate** | Audio must not be transmitted until Gemini is ACTIVE | Gate frame `session_ready` sent in `server.py:3392–3405` | 🟢 **COMPLIANT** |
| **Patient Privacy & Safety** | Patient mode must not permit switching clinical files | `tools = []` strictly set; API 2 isolated in `server.py:2915–2935` | 🟢 **COMPLIANT** |
| **Fail-Closed Unassigned Rejection** | Unassigned speakers must not access data | Code `4003` (`YSPEAK_CLOSE_UNAUTHORIZED`) in `server.py:2790–2805` | 🟢 **COMPLIANT** |
| **Anti-Cloning efuse Verification** | Mismatched efuse MAC vs NVS blocks boot and logs identity_mismatch | efuse check in `main.c:1340–1365` | 🟢 **COMPLIANT** |
| **Config Sync & Heartbeat Ack** | Heartbeat reports applied_config_version for OTA sync | `applied_config_version: 7` in `main.c:795–805`, `/v1/heartbeat` & `/v1/config` in `server.py:440–490` | 🟢 **COMPLIANT** |
| **Code Health & Syntax** | No runtime syntax regressions | Verified compilation across Python and C sources | 🟢 **COMPLIANT** |

---

## 4. Sentinel Execution Seal

All changes have been cross-checked line-by-line against the specification document ("The Bible"). The architecture is synchronized across the firmware, backend voice gateway, and web dashboard. Future modifications must append to this ledger with exact line numbers and architectural justification.
