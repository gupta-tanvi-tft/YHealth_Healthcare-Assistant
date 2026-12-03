# YHealth Speaker: IP & Fleet Independence Guide
*A comprehensive, easy-to-understand manual for zero-hardcoding, scalable deployment, and conference/production readiness.*

---

## 1. Executive Summary: The "Big Tech" Rule

When companies like Google (Google Home) or Amazon (Echo/Alexa) ship millions of smart speakers, they never hardcode:
* ❌ An IP address (e.g. `192.168.1.50`)
* ❌ A Wi-Fi network name or password
* ❌ A user's name or persona (e.g. "Dr. Makkar")

**Why?** Because local IP addresses are temporary and change on every Wi-Fi router. A device with hardcoded IPs or names breaks the moment you leave your office.

Instead, the YHealth Smart Speaker is built on **Three Pillars of Independence**:

```mermaid
flowchart TD
    subgraph "Zero-Hardcoding Production Model"
        A["Hardware Chip (ESP32-S3)<br/>Burned Factory MAC Address"] --> B["Any Wi-Fi Network Anywhere<br/>(Captive Portal on Phone)"]
        B --> C["Global Cloud Domain via DNS<br/>(speaker.yhealth.me:443)"]
        C --> D["Cloud Device Registry<br/>(Who owns this MAC?)"]
        D --> E["Dynamic Clinical Persona<br/>(Doctor Samarth, Patient, Conference Demo)"]
    end
```

---

## 2. The Three Pillars of Independence

### Pillar 1: 100% IP-Independent (Global Cloud Domain)
* **The Reality:** Every router gives connected devices different local IPs (e.g., `192.168.1.x` at home, `10.x.x.x` in an office, `172.20.x.x` at a conference).
* **The Solution:** The speaker **never stores an IP**. The firmware targets one global domain name (**FQDN**):
  $$\text{Target Domain: } \mathbf{speaker.yhealth.me:443} \text{ (SSL/TLS wss://)}$$
* **How it works:** When the speaker joins *any* Wi-Fi in the world, the router’s DHCP provides DNS. The speaker resolves `speaker.yhealth.me` automatically. You never need to know the local IP subnet.

---

### Pillar 2: 100% Laptop-Independent (Wi-Fi Setup on Phone)
* **The Reality:** When taking the speaker to a conference, clinic, or hotel, you cannot carry a laptop with USB cables to change Wi-Fi.
* **The Solution:** Built-in **Captive Portal** (SoftAP).
* **How it works:**
  1. If the speaker cannot find known Wi-Fi, or if you **hold the BOOT button for 5 seconds**, it broadcasts its own setup hotspot: **`YHealth-Setup`**.
  2. Take out any smartphone and connect to `YHealth-Setup`.
  3. A browser popup opens automatically (`http://192.168.4.1`).
  4. Select the venue's Wi-Fi, type the password, and click **Save & Connect**.
  5. The speaker saves the credentials to its internal NVS flash and restarts. 
  * **Result:** Setup takes 30 seconds from any phone. Zero cables, zero laptops.

---

### Pillar 3: 100% Identity-Independent (Hardware MAC Registry)
* **The Reality:** You should never flash different firmware for different doctors or patients. Every speaker receives the **identical firmware binary**.
* **The Solution:** Factory-burned **MAC Address** + Cloud Device Registry.
* **How it works:**
  1. Every ESP32 chip has a unique MAC address permanently burned into silicon at the factory (e.g. `28:84:85:B2:BB:C8`).
  2. On boot, the speaker queries the central cloud registry:
     ```http
     POST https://bs.y-health.in:9090/api/hardware/device-lookup
     Content-Type: application/json
     { "mac": "28:84:85:B2:BB:C8", "device_id": "SPK-000001" }
     ```
  3. The cloud database looks up who owns that hardware unit:
     * If assigned to Dr. Samarth Gupta $\rightarrow$ returns `role="doctor"`, starts clinical OPD voice engine.
     * If assigned to Patient Himanshu $\rightarrow$ returns `role="patient"`, starts vitals and reminder voice engine.
     * If at a medical conference $\rightarrow$ an admin changes the assignment in the Web Dashboard to "Conference Demo" with **zero hardware changes**.

---

## 3. Codebase Map: Where Everything Is Located

| Layer | Configuration Item | File Path & Location | Purpose |
| :--- | :--- | :--- | :--- |
| **Firmware Default** | Cloud Server Host & Port | [`hardware/sdkconfig`](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/hardware/sdkconfig#L605-L607) | Default build target (`speaker.yhealth.me`, `443`, `TLS=y`) |
| **Hardware Identity** | MAC & Device ID Resolution | [`hardware/main/main.c`](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/hardware/main/main.c#L1624-L1650) | Reads factory MAC and determines `SPK-XXXXXX` |
| **Cloud Registry** | Device Lookup HTTPS Task | [`hardware/main/main.c`](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/hardware/main/main.c#L860-L930) | Queries `bs.y-health.in:9090` to fetch doctor/patient role |
| **Wi-Fi Portal** | Captive Portal Web Form | [`hardware/main/wifi_driver/captive_portal.c`](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/hardware/main/wifi_driver/captive_portal.c#L240-L265) | Renders phone setup UI (`http://192.168.4.1`) |
| **USB CLI** | Zero-Recompile Commands | [`hardware/main/main.c`](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/hardware/main/main.c#L1403-L1422) | Listens for `SET_SERVER` / `SET_WIFI` via Serial |
| **Backend Gateway** | Dynamic WebSocket Endpoint | [`speaker-backend/server.py`](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/speaker-backend/server.py#L2873-L3084) | Handles `/ws/live/{device_id}` and routes Doctor vs Patient |
| **Backend Environment** | Ports & External API URLs | [`speaker-backend/.env`](file:///c:/Users/tanvi-admin/Downloads/YHealth_Healthcare-Assistant/speaker-backend/.env#L1-L33) | Configures ports, Redis, and clinical staging endpoints |

---

## 4. The 3 Standard Workflows

### Scenario A: Local Development & Debugging (On your Laptop)
When you are writing new backend features and want to test them before pushing to GitHub:

1. **Start the local backend:**
   ```powershell
   cd speaker-backend
   python server.py
   ```
   *(Server starts listening on `0.0.0.0:8008`)*
2. **Point the speaker to your laptop (Choose ONE method):**
   * **Via USB Serial (Fastest):** Send in Serial Monitor:
     ```text
     SET_SERVER:<YOUR_PC_IP>:8008
     ```
   * **Via Phone Setup:** Connect to `YHealth-Setup`, go to Advanced Settings, enter your laptop's IP and port `8008`.
3. **Debug:** Speak to the device; all logs appear in your local terminal.

---

### Scenario B: Pushing to GitHub & Server Deployment (DevOps)
Once your changes are verified and ready for production:

1. **Keep `hardware/sdkconfig` clean:**
   Ensure `hardware/sdkconfig` points to the official cloud domain:
   ```ini
   CONFIG_ASSISTANT_SERVER_IP="speaker.yhealth.me"
   CONFIG_ASSISTANT_SERVER_PORT="443"
   CONFIG_ASSISTANT_SERVER_USE_TLS=y
   ```
2. **Push your code:**
   ```powershell
   git add .
   git commit -m "feat: updated backend logic"
   git push origin main
   ```
3. **DevOps Deployment:**
   * DevOps pulls `speaker-backend/` on the cloud server.
   * The server runs behind an SSL reverse proxy (Nginx) at `wss://speaker.yhealth.me/ws/live`.
   * **No code changes are needed on the server** because the backend reads `0.0.0.0` and `.env`.

---

### Scenario C: Taking the Speaker to a Conference or Clinic
When you pack the speaker in a box and take it to any venue:

1. **Power on the speaker** at the venue.
2. If it does not find Wi-Fi, hold the **BOOT button for 5 seconds** until the LED turns orange.
3. On your phone, connect to **`YHealth-Setup`**.
4. Pick the venue's Wi-Fi (or your phone's mobile hotspot) and enter the password.
5. Click **Save & Connect**.
6. **Done!** The speaker connects to the venue Wi-Fi, resolves `speaker.yhealth.me`, validates the SSL certificate via SNTP time sync, fetches its role from the cloud database, and starts speaking within 15 seconds.

---

## 5. Troubleshooting & Frequently Asked Questions

#### Q1: "The speaker is saying 'Dr. Makkar' instead of Dr. Samarth Gupta or Patient Himanshu. Why?"
* **Root Cause:** The speaker queried the cloud lookup API, but either the device ID was unregistered (e.g. legacy 3-digit `SPK-001` vs 6-digit `SPK-000001`) or the request failed, triggering the legacy default fallback.
* **Fix:** Verify the device MAC is registered in the cloud database at `POST https://bs.y-health.in:9090/api/hardware/device-lookup`. Once mapped, the cloud automatically returns the correct doctor or patient name.

#### Q2: "I switched to a new Wi-Fi and the LED stays Red / Sleep. Why?"
* **Root Cause:** The speaker is trying to connect to a server that is unreachable on that network (e.g. an old local IP from another house, or port 443 without an active internet connection).
* **Fix:** Hold the BOOT button for 5 seconds to open `YHealth-Setup`. Connect on your phone and ensure the host is set to `speaker.yhealth.me` on port `443`.

#### Q3: "Do I ever need to re-flash the firmware when moving between cities or Wi-Fis?"
* **No.** Once flashed with the standard production build, the firmware is 100% location and network agnostic. All networking is handled via phone Wi-Fi setup, and all personas are handled via cloud database lookup.
