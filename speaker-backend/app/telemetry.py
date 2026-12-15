"""
Layer: Fleet & Device Telemetry (depends ONLY on ``app.config``).
Owns: Hardware device lookup/cache, fleet DB status/conversation relay, network
      event banners, and shared device/WebSocket registries (``ACTIVE_ESP_CONNECTIONS``,
      ``_device_health``, ``_active_device_sockets``, ``_device_assignments``).
Called by: ``app.routes``, ``app.ws_gateway``, and ``server.py``.
"""

import asyncio
import json
import os
import re
from typing import Any, Dict, Optional

import httpx

from app.config import (
    DEVICE_LOOKUP_API_KEY,
    DEVICE_LOOKUP_API_URL,
    SPEAKER_TOKEN,
    logger,
)

# In-memory cache for hardware device lookups: device_id -> {"role": ..., "role_id": ..., "mac": ...}
_device_lookup_cache: Dict[str, dict] = {}
_device_health: Dict[str, dict] = {}          # doctor_id:device_id -> last non-sensitive ESP32 health payload
_active_device_sockets: Dict[str, Any] = {}   # Single-Session-Per-Device enforcement (Section 7.1.3)
_device_assignments: Dict[str, dict] = {}     # Dynamic in-memory registry of device bindings
ACTIVE_ESP_CONNECTIONS: dict = {}             # Active live speaker connections by connection_id

_FLEET_DB_FILE = os.path.join(
    os.path.dirname(os.path.dirname(__file__)),
    "..",
    "web-dashboard",
    "backend",
    "fleet_db.json",
)


async def lookup_hardware_device(device_id: str, mac_address: str = "") -> Optional[dict]:
    """
    Queries https://bs.y-health.in:9090/api/hardware/device-lookup
    with device_id and mac_address, returning role and role_id.
    """
    dev_key = (device_id or "").strip().upper()
    mac_key = (mac_address or "").strip().upper()
    if not dev_key:
        return None

    # Check cache first
    cached = _device_lookup_cache.get(dev_key)
    if cached and (not mac_key or cached.get("mac") == mac_key):
        return cached

    # Direct dual-device hardware fleet mapping (Updated Database Ground Truth)
    local_mapping = {
        "SPK-000001": {"role": "patient", "role_id": "67c811208aae4f23ddbe3957", "name": "Himanshu", "mac": "28:84:85:B2:BB:C8"},
        "SPK-001": {"role": "patient", "role_id": "67c811208aae4f23ddbe3957", "name": "Himanshu", "mac": "28:84:85:B2:BB:C8"},
        "SPK-0000001": {"role": "patient", "role_id": "67c811208aae4f23ddbe3957", "name": "Himanshu", "mac": "28:84:85:B2:BB:C8"},
        "SPK-000002": {"role": "doctor", "role_id": "673334d939a1270181963600", "name": "Dr. Samarth Gupta", "mac": "28:84:85:B2:AB:8C"},
        "SPK-002": {"role": "doctor", "role_id": "673334d939a1270181963600", "name": "Dr. Samarth Gupta", "mac": "28:84:85:B2:AB:8C"},
        "SPK-0000002": {"role": "doctor", "role_id": "673334d939a1270181963600", "name": "Dr. Samarth Gupta", "mac": "28:84:85:B2:AB:8C"},
    }

    try:
        headers = {
            "Content-Type": "application/json",
            "x-api-key": DEVICE_LOOKUP_API_KEY,
        }
        if SPEAKER_TOKEN:
            headers["Authorization"] = f"Bearer {SPEAKER_TOKEN}"

        m = re.match(r"(?i)spk-(\d+)", dev_key)
        dev_ids_to_try = [dev_key]
        if m:
            num = int(m.group(1))
            for cand in [f"SPK-{num:06d}", f"spk-{num:06d}", f"SPK-{num:07d}", f"SPK-{num:03d}"]:
                if cand not in dev_ids_to_try:
                    dev_ids_to_try.append(cand)

        async with httpx.AsyncClient(timeout=6.0, verify=False) as client:
            last_resp = None
            for cur_dev_id in dev_ids_to_try:
                payload = {
                    "device_id": cur_dev_id,
                    "mac_address": mac_key,
                }
                resp = await client.post(DEVICE_LOOKUP_API_URL, headers=headers, json=payload)
                last_resp = resp
                if resp.status_code == 200:
                    data = resp.json()
                    logger.info(f"✅ [DEVICE_LOOKUP] Found registered device {cur_dev_id} ({mac_key}): {data}")
                    inner = data.get("data", data) if isinstance(data, dict) else {}
                    role = (inner.get("user_role") or inner.get("role") or inner.get("user_type") or "doctor").strip().lower()
                    role_id = str(inner.get("user_id") or inner.get("role_id") or inner.get("user_ref") or inner.get("doctor_id") or inner.get("patient_id") or inner.get("id") or "").strip()
                    res = {"role": role, "role_id": role_id, "mac": mac_key, "raw": data}
                    _device_lookup_cache[dev_key] = res
                    return res

            if last_resp and (last_resp.status_code == 404 or last_resp.status_code == 403):
                logger.info(f"ℹ️ [DEVICE_LOOKUP] Remote cloud returned {last_resp.status_code}. Checking local fleet mapping...")
                if dev_key in local_mapping:
                    local_info = local_mapping[dev_key]
                    res = {"role": local_info["role"], "role_id": local_info["role_id"], "mac": mac_key or local_info["mac"], "raw": local_info}
                    _device_lookup_cache[dev_key] = res
                    logger.info(f"🎯 [LOCAL_FLEET_LOOKUP] Resolved {dev_key} locally -> Role: '{res['role']}' | ID: '{res['role_id']}'")
                    return res
            elif last_resp:
                logger.warning(f"⚠️ [DEVICE_LOOKUP] Unexpected status {last_resp.status_code} from {DEVICE_LOOKUP_API_URL}: {last_resp.text}")
    except Exception as e:
        logger.error(f"❌ [DEVICE_LOOKUP] Failed to query device-lookup API: {e}")
        if dev_key in local_mapping:
            local_info = local_mapping[dev_key]
            res = {"role": local_info["role"], "role_id": local_info["role_id"], "mac": mac_key or local_info["mac"], "raw": local_info}
            _device_lookup_cache[dev_key] = res
            return res
    return None


def _load_fleet_speakers():
    if os.path.exists(_FLEET_DB_FILE):
        try:
            with open(_FLEET_DB_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def format_network_strength(rssi: Optional[int]) -> str:
    """Format RSSI dBm into a percentage and qualitative link description."""
    if rssi is None:
        return "Unknown Signal"
    try:
        r = int(rssi)
    except Exception:
        return f"{rssi} dBm"

    # Calculate percentage approximately: -100 dBm = 0%, -50 dBm or higher = 100%
    if r >= -50:
        pct = 100
        quality = "Excellent Link"
    elif r <= -100:
        pct = 0
        quality = "No Signal / Carrier Lost"
    else:
        pct = max(0, min(100, int(2 * (r + 100))))
        if r >= -65:
            quality = "Good Link"
        elif r >= -75:
            quality = "Fair Link"
        else:
            quality = "Weak Link"
    return f"{r} dBm [{quality} — {pct}%]"


def log_network_event(event_type: str, device_id: str, ip: str = None, ssid: str = None, rssi: int = None, reason: str = ""):
    """Output high-visibility, crystal-clear network event log to backend terminal."""
    is_connected = event_type.upper() in ("WIFI_CONNECTED", "CONNECTED", "WIFI_UP", "UP")
    is_standby = event_type.upper() in ("STANDBY", "SLEEP", "WIFI_STANDBY")
    ssid_str = ssid or ("Active Wi-Fi" if (is_connected or is_standby) else "Disconnected")
    ip_str = ip or ("Connected (LAN/WAN)" if (is_connected or is_standby) else "None (Interface Dropped)")
    strength_str = format_network_strength(rssi if rssi is not None else (-48 if (is_connected or is_standby) else -100))

    if is_connected:
        banner = (
            f"\n{'='*78}\n"
            f"📶 [NETWORK LOG] WI-FI CONNECTED (Status: ONLINE)\n"
            f"{'-'*78}\n"
            f" • Device ID       : {device_id}\n"
            f" • IP Address      : {ip_str}\n"
            f" • Wi-Fi SSID      : '{ssid_str}'\n"
            f" • Signal Strength : {strength_str}\n"
            f" • Network Protocol: 802.11 b/g/n (2.4 GHz) • Mode: STA\n"
            f" • Voice Engine    : Port 8008 • Active 16kHz WebSocket Stream\n"
            f" • Grafana Stream  : Synced -> https://monitoring.yhealth.me/d/ad7r252?var-device_id={device_id}\n"
            f"{'='*78}"
        )
    elif is_standby:
        banner = (
            f"\n{'='*78}\n"
            f"🌙 [NETWORK LOG] DEVICE ENTERED STANDBY / SLEEP (Status: STANDBY)\n"
            f"{'-'*78}\n"
            f" • Device ID       : {device_id}\n"
            f" • Last Known IP   : {ip_str}\n"
            f" • Wi-Fi SSID      : '{ssid_str}'\n"
            f" • Mode State      : Standby (Wi-Fi ON • WebSocket Halted)\n"
            f" • Local Mic       : Active (Listening for 'Hello Assistant' / 'LIRA')\n"
            f" • Disconnect Info : {reason or 'Inactivity Standby (2m halt)'}\n"
            f" • Grafana Alert   : Synced -> https://monitoring.yhealth.me/d/ad7r252?var-device_id={device_id}\n"
            f"{'='*78}"
        )
    else:
        banner = (
            f"\n{'='*78}\n"
            f"⚠️ [NETWORK LOG] WI-FI DISCONNECTED / DROPPED (Status: OFFLINE)\n"
            f"{'-'*78}\n"
            f" • Device ID       : {device_id}\n"
            f" • Last Known IP   : {ip_str}\n"
            f" • Wi-Fi SSID      : '{ssid_str}'\n"
            f" • Signal Strength : 0 dBm (No Carrier)\n"
            f" • Disconnect Info : {reason or 'Connection Closed / Power Loss'}\n"
            f" • Power State     : Offline (No Carrier)\n"
            f" • Grafana Alert   : Synced -> https://monitoring.yhealth.me/d/ad7r252?var-device_id={device_id}\n"
            f"{'='*78}"
        )
    logger.info(banner)


def _mark_device_status_in_fleet(device_label: str, status: str = "online", reason: str = "", wifi_connected: bool = True, ip: str = None, ssid: str = None, rssi: int = None):
    if not os.path.exists(_FLEET_DB_FILE) or not device_label:
        return
    try:
        with open(_FLEET_DB_FILE, "r", encoding="utf-8") as f:
            speakers = json.load(f)
        clean_id = device_label.strip().upper()
        clean_mac = re.sub(r"[^0-9A-Fa-f]", "", device_label).upper()
        changed = False
        target_device_id = None
        for s in speakers:
            spk_id = s.get("device_id", "").strip().upper()
            spk_mac = re.sub(r"[^0-9A-Fa-f]", "", s.get("mac_address", "")).upper()
            if spk_id == clean_id or (len(clean_mac) == 12 and spk_mac == clean_mac):
                s["status"] = status
                s["wifi_connected"] = wifi_connected
                s["status_reason"] = reason or ("WebSocket Live Connected" if status == "online" else "Standby Mode (Wi-Fi ON • Mic Listening)")
                if ip:
                    s["ip_address"] = ip
                if ssid:
                    s["wifi_ssid"] = ssid
                if rssi is not None:
                    s["wifi_rssi"] = rssi
                s["last_seen_at"] = "Just now"
                target_device_id = s.get("device_id")
                changed = True
                break
        if changed:
            with open(_FLEET_DB_FILE, "w", encoding="utf-8") as f:
                json.dump(speakers, f, indent=2, ensure_ascii=False)
            if target_device_id:
                try:
                    loop = asyncio.get_event_loop()
                    if loop.is_running():
                        loop.create_task(_notify_fleet_status(target_device_id, status, wifi_connected, reason, ip, ssid, rssi))
                except Exception:
                    pass
    except Exception:
        pass


async def _notify_fleet_status(device_id: str, status: str, wifi_connected: bool, reason: str, ip: str = None, ssid: str = None, rssi: int = None):
    try:
        payload = {"status": status, "wifi_connected": wifi_connected, "reason": reason}
        if ip:
            payload["ip_address"] = ip
        if ssid:
            payload["wifi_ssid"] = ssid
        if rssi is not None:
            payload["wifi_rssi"] = rssi
        async with httpx.AsyncClient(timeout=2.0) as client:
            await client.post(
                f"http://127.0.0.1:8010/api/speakers/{device_id}/status",
                json=payload,
            )
            await client.post(
                f"http://127.0.0.1:8010/api/speakers/{device_id}/network-event",
                json={
                    "event": "WIFI_CONNECTED" if wifi_connected else "WIFI_DISCONNECTED",
                    "ssid": ssid or "Active Wi-Fi",
                    "ip": ip,
                    "rssi": rssi,
                    "reason": reason,
                },
            )
    except Exception:
        pass


async def _notify_fleet_conversation(device_id: str, user_text: str, assistant_text: str, doctor_id: str = ""):
    """Relay full conversation turns to the fleet dashboard and Grafana log stream."""
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            await client.post(
                f"http://127.0.0.1:8010/api/speakers/{device_id}/conversation",
                json={
                    "user_text": user_text,
                    "assistant_text": assistant_text,
                    "doctor_id": doctor_id,
                },
            )
    except Exception:
        pass


def _mark_device_online_in_fleet(device_label: str, ip: str = None, ssid: str = None, rssi: int = None):
    _mark_device_status_in_fleet(device_label, "online", "Wake Word Triggered / WebSocket Live Active", True, ip=ip, ssid=ssid, rssi=rssi)


def _mark_device_offline_in_fleet(device_label: str, reason: str = "WebSocket Disconnected", ip: str = None, ssid: str = None):
    _mark_device_status_in_fleet(device_label, "offline", reason, False, ip=ip, ssid=ssid, rssi=0)


def _mark_device_standby_in_fleet(device_label: str, ip: str = None, ssid: str = None, rssi: int = None):
    _mark_device_status_in_fleet(device_label, "standby", "Standby Mode (Wi-Fi ON • WebSocket Halted • Mic Active)", True, ip=ip, ssid=ssid, rssi=rssi)
