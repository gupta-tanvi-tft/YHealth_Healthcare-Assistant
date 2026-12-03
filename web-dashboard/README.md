# YHealth Speaker Fleet Dashboard

> **Real-time Hospital Fleet Monitoring & Control Interface**  
> Combines a React + Vite + Tailwind CSS frontend (`web-dashboard/frontend`) with a lightweight FastAPI backend (`web-dashboard/backend`) running on Port `8010`.

---

## ⚡ 1-Click Launch

To run the complete dashboard (both Backend API and Frontend Web UI) with one click:
👉 Go to the project root and double-click **`start_dashboard.bat`**  
*(This starts both servers and opens `http://localhost:5173` automatically in your browser!)*

---

## 🌟 What This Dashboard Does (In Simple Words)

1. **Live Speaker Monitoring:** Shows every smart speaker in the clinic (e.g. Dr. Makkar's desk, ICU 1, Room 204).
2. **Real-time Status Badges:** Instantly shows whether each speaker is **● ONLINE** (talking), **◐ STANDBY** (waiting for "Hello Assistant"), or **○ OFFLINE** (turned off).
3. **Wi-Fi & Battery/Power Health:** Displays current Wi-Fi network name, signal strength (RSSI), and connection health.
4. **Volume & Modes Control:** Lets clinic administrators adjust speaker settings and test audio directly from the web browser.
5. **Zero-Trust Security:** Protects clinical controls with password security and brute-force protection.

---

## 🛠️ Manual Development Setup

If you prefer running the servers manually from your terminal:

### 1. Fleet Backend API (Port 8010)
```powershell
cd web-dashboard\backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
python app.py
```
* The API runs at: `http://localhost:8010`
* Swagger interactive docs: `http://localhost:8010/docs`

### 2. Frontend Web Interface (Port 5173)
In a separate terminal window:
```powershell
cd web-dashboard\frontend
npm install
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
npm run dev
```
* Open your browser at: `http://localhost:5173`

---

## 🔗 Connection to Voice Backend

* The voice streaming backend lives in `speaker-backend/server.py` and runs on Port `8008`.
* When a physical speaker boots up and connects to `speaker-backend`, it sends a status heartbeat to `web-dashboard/backend` (:8010) so the dashboard updates in real time.

---

## 🔒 Data Safety & Privacy
* The dashboard displays clinic room assignments and hardware telemetry.
* Private patient medical records and Gemini conversations are handled securely by `speaker-backend` and are never exposed in unauthenticated frontend logs.
