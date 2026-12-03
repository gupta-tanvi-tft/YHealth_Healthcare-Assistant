# YHealth Smart Speaker Firmware (`hardware/`)

> **Embedded C Audio Firmware for the Waveshare ESP32-S3-AUDIO Development Board**  
> Powers the physical smart speaker in clinic offices: captures doctor speech, plays back natural AI responses, displays glowing LED status feedback, and manages Wi-Fi.

---

## ⚡ 1-Click Flash & Monitor

To compile and upload new code directly to your plugged-in USB speaker:
👉 **Double-click `flash_monitor.bat`**  
*(Automatically detects your USB COM port, compiles the C code, flashes the ESP32-S3 chip, and opens the live monitor).*

---

## 📁 What is in this Folder?

| File / Folder | What it is |
| :--- | :--- |
| **`main/main.c`** | The 1,400-line central firmware core: audio recording, FreeRTOS tasks, RMS silence detection, and WebSocket communication. |
| **`main/hardeware_driver/`** | Audio chip drivers: **ES7210** (microphone ADC), **ES8311** (speaker DAC), and **TCA9555** (power amplifier & buttons). |
| **`main/rgb_led_driver/`** | Fast RMT hardware driver for the 7x WS2812 glowing RGB LEDs on top of the speaker. |
| **`main/led_config.h`** | The single source of truth for all LED colors (Parrot Green, Soft Pink, Pastel Green, Teal Blue). |
| **`main/wifi_driver/`** | Wi-Fi station mode with auto-reconnection and a phone-based setup hotspot (Captive Portal). |
| **`main/wakeword_engine.c`**| Local on-device keyword engine that listens for "Hello Assistant" with zero cloud token usage. |
| **`partitions.csv`** | Flash memory layout (4 MB app code, 1 MB web storage, NVS configuration memory). |
| **`CMakeLists.txt`** | ESP-IDF build system definition. |
| **`flash_monitor.bat`** | 1-click automatic USB flashing script. |

---

## 📖 Complete Technical Deep-Dive

For the complete technical breakdown including:
* Detailed circuit pinout diagrams (I2C, I2S, RMT, GPIOs).
* FreeRTOS dual-core task priorities & memory stacks.
* 64KB RingBuffer mechanics and jitter-absorption timing.
* Captive Portal DNS hijacking mechanics.

👉 Read the official **[Hardware Deep-Dive Technical Documentation](../documentation/HARDWARE_DEEP_DIVE_TECHNICAL_DOCUMENTATION.md)**.
