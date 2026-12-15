// ============================================================================
// main.c — YHealth Smart Speaker Firmware (ESP32-S3)
// ============================================================================
// This is the brain of the smart speaker. It runs several FreeRTOS tasks:
//   - mic_stream_task    : Reads 16 kHz mic audio, runs high-pass filter & VAD/
//                          wakeword ("LIRA" / "HELLO ASSISTANT"), compresses with
//                          IMA-ADPCM, and streams to the cloud over WebSocket.
//   - audio_playback_task: Reads decoded PCM audio out of the ring buffer and
//                          plays it through the ES8311 speaker DAC.
//   - websocket_event_handler: Receives JSON events & ADPCM/PCM audio from
//                          `speaker.yhealth.me` and feeds the ring buffer.
//   - led_task / button_task / usb_serial_listener_task: Drives the 7 RGB LEDs,
//                          hardware buttons (Vol+/Vol-/Mute/Interrupt), and USB
//                          commands (SET_WIFI, SET_SERVER, SET_ID).
// ============================================================================

#include "bsp_board.h"
#include "driver/gpio.h"
#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_timer.h"
#include "esp_websocket_client.h"
#include "freertos/FreeRTOS.h"
#include "freertos/ringbuf.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "rgb_led_driver.h"
#include "wakeword_engine.h"
#include "wifi_connect.h"
#include "captive_portal.h"
#include "esp_wifi.h"
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "esp_sntp.h"
#include "cJSON.h"
#include "ima_adpcm.h"
#include "esp_afe_sr_iface.h"
#include "esp_afe_sr_models.h"
#include "esp_afe_config.h"
#include "esp_mn_iface.h"
#include "esp_mn_models.h"
#include "esp_mn_speech_commands.h"
#include "model_path.h"

static const char *TAG = "GEMINI_ASSISTANT";

// ==========================================================
// CONFIGURATION
// ==========================================================
#ifndef CONFIG_ASSISTANT_SERVER_PORT
#define CONFIG_ASSISTANT_SERVER_PORT "8008"
#endif

#define SERVER_IP CONFIG_ASSISTANT_SERVER_IP
#define SERVER_PORT CONFIG_ASSISTANT_SERVER_PORT

// --- Dynamic NVS-provisioned server overrides (USB Flash from Dashboard) ---
static char s_nvs_server_host[128] = {0};  // e.g. "speakermonitoring.yhealth.me"
static char s_nvs_server_port[8]   = {0};  // e.g. "443" or "8008"
static bool s_nvs_server_tls       = false;
static bool s_has_nvs_server       = false;

// --- Dynamic NVS-provisioned Role & Role ID (Doctor HCP vs Patient) ---
static char s_nvs_role[16]         = "doctor"; // "doctor" (HCP) or "patient"
static char s_nvs_role_id[64]      = {0};      // Dynamic Doctor ID (e.g. DOC-404) or Patient ID
static bool s_has_nvs_role         = false;

#define SAMPLE_RATE 16000
#define CHANNELS 2        // ES7210 hardware input channels
#define CHUNK_SAMPLES 512 // 32 ms @ 16 kHz
#define CHUNK_MONO_BYTES (CHUNK_SAMPLES * sizeof(int16_t))

#define VAD_WAKE_THRESHOLD_RMS 75.0f  // start a session
#define VAD_ACTIVE_THRESHOLD_RMS 55.0f // "user is talking" (after 120Hz HPF)
#define WAKE_CONFIRM_CHUNKS                                                    \
  2 // need 2 loud chunks (~64 ms) so clicks don't wake us
#define MIN_SPEECH_DURATION_MS 350 // ignore brief 1-word noise blips (e.g. 'me', 'team')
#define SILENCE_TIMEOUT_MS 280     // trailing silence after AFE VAD drops (300+280 = 580 ms total)
#define IDLE_STANDBY_TIMEOUT_S 120 // 2 minutes inactivity => Sleep / Standby
#define INACTIVITY_SLEEP_TIMEOUT_S                                             \
  120 // 2 minutes (120 s) => Disconnect & Sleep
#define GEMINI_RESPONSE_TIMEOUT_MS 25000 // 25s to allow slow patient API tool-call execution
#define MIC_HOLDOFF_AFTER_PLAYBACK_MS                                          \
  150 // keep mic muted briefly after speaker stops (AEC handles echo tail)
#define BARGE_IN_THRESHOLD_RMS                                                 \
  200.0f // deliberate speech while the speaker is active
#define BARGE_IN_CONFIRM_CHUNKS 5 // 160 ms confirms barge-in speech

// Playback (matched to commit 31bb570 with jitter-free buffering)
#define PLAYBACK_RB_SIZE          65536 // 2.0 s of 16 kHz mono s16
#define PLAYBACK_PREBUFFER_BYTES  2048  // 64 ms cushion before (re)starting playback (low-latency start)
#define PLAYBACK_STALL_TIMEOUT_MS 6000  // Tolerate tool-call gaps mid-turn
#define PLAYBACK_TAIL_FLUSH_MS    150   // Play short tail if turn_complete is late (low-latency end)

// ==========================================================
// STATE
// ==========================================================
typedef enum {
  CONV_STATE_SLEEP = 0, // LED_COLOR_SLEEP    (0x32F014 Parrot Green)
  CONV_STATE_STANDBY,   // LED_COLOR_STANDBY  (0x32F014 Parrot Green)
  CONV_STATE_LISTENING, // LED_COLOR_LISTENING (0xF573A5 Soft Pink)
  CONV_STATE_THINKING,  // LED_COLOR_THINKING  (0x5AE182 Pastel Green)
  CONV_STATE_SPEAKING   // LED_COLOR_SPEAKING  (0x0FD2E6 Teal Blue)
} conv_state_t;

static volatile conv_state_t s_conv_state = CONV_STATE_STANDBY;
static volatile bool s_ws_sleep = false;
static volatile bool s_button_locked_sleep = false; // SET button conference mute lock
static volatile bool s_sleep_countdown_active = false;
static volatile int64_t s_sleep_countdown_start_ms = 0;
static char s_sleep_countdown_reason[64] = "inactivity";
static volatile bool s_pending_wake_event = false;
static TaskHandle_t s_ws_maintenance_task_handle = NULL;
static volatile int64_t s_last_speech_time_ms = 0;
static volatile int64_t s_playback_ended_time_ms = 0;
static volatile int64_t s_last_audio_rx_ms = 0;
static volatile int64_t s_sleep_entered_ms = 0;
static volatile int64_t s_ws_connected_ms = 0;

typedef struct {
  esp_codec_dev_handle_t play_dev;
  int total_audio_read;
  volatile bool is_playing;
} ws_playback_ctx_t;

static esp_websocket_client_handle_t s_persistent_ws_client = NULL;
static SemaphoreHandle_t s_ws_connect_mutex = NULL;
static SemaphoreHandle_t s_ws_send_mutex = NULL;
static volatile bool s_ws_connected = false;
static volatile int64_t s_ws_start_ms = 0;
static ws_playback_ctx_t s_playback_ctx;
static RingbufHandle_t s_audio_play_rb = NULL;
static RingbufHandle_t s_aec_ref_rb = NULL; // Playback reference ring buffer for esp-sr AEC
static volatile bool s_aec_ref_reset = false; // Clears residual reference cache on flush/finish
static volatile bool s_turn_complete = false;
static volatile bool s_end_conversation_after_playback = false;
static volatile bool s_status_only_after_playback = false;
static volatile size_t s_buffered_bytes = 0;
static volatile bool s_is_prebuffering = true;
static volatile size_t s_dropped_bytes = 0;
static char s_device_id[32] = "SPK-000001"; // Progressive device identifier (e.g., SPK-000001)
static char s_mac_str[24] = "00:00:00:00:00:00"; // Hardware Wi-Fi STA MAC
static bool s_device_lookup_done = false;
static volatile bool s_session_ready = false; // YSpeak Protocol session_ready gate
static volatile bool s_use_adpcm = false;     // Negotiated via session_ready ("codec":"adpcm")
static adpcm_state_t s_mic_adpcm_state = {0, 0};

// odd-byte carry so the PCM stream always stays 16-bit aligned
static uint8_t s_odd_byte = 0;
static bool s_has_odd_byte = false;

static volatile bool s_boot_anim_done = false;
static volatile uint64_t s_vol_overlay_until_ms = 0;
static volatile int s_vol_overlay_level = 0;
static void show_volume(int vol);

static inline int64_t now_ms(void) { return esp_timer_get_time() / 1000; }

// ==============================================================================
// RING BUFFER BYTE ACCOUNTING (Thread-safe between WebSocket producer & Playback consumer)
// ==============================================================================
// The WebSocket task writes audio chunks into `s_audio_play_rb` (producer), while
// `audio_playback_task` reads them out to the speaker DAC (consumer). Atomic ops
// let both cores update `s_buffered_bytes` without a mutex or race condition.
static inline void buffered_add(size_t n) {
  __atomic_fetch_add(&s_buffered_bytes, n, __ATOMIC_SEQ_CST); // Atomically add `n` bytes pushed into ring buffer
}
static inline void buffered_sub(size_t n) {
  size_t cur = __atomic_load_n(&s_buffered_bytes, __ATOMIC_SEQ_CST); // Read current queued byte count
  size_t nv;
  do {
    nv = (cur > n) ? (cur - n) : 0; // Clamp at 0 so counter can never underflow below zero
  } while (!__atomic_compare_exchange_n(&s_buffered_bytes, &cur, nv, false,
                                        __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)); // Retry if another core updated `s_buffered_bytes`
}
static inline size_t buffered_get(void) {
  return __atomic_load_n(&s_buffered_bytes, __ATOMIC_SEQ_CST); // Thread-safe read of queued playback bytes
}

static float compute_pcm_rms(const int16_t *pcm_samples, int num_samples) {
  if (num_samples <= 0)
    return 0.0f;
  double sum_sq = 0.0;
  for (int i = 0; i < num_samples; i++)
    sum_sq += (double)pcm_samples[i] * (double)pcm_samples[i];
  return (float)sqrt(sum_sq / num_samples);
}

static bool payload_contains(const char *p, int len, const char *needle) {
  int nl = (int)strlen(needle);
  if (!p || len < nl)
    return false;
  for (int i = 0; i <= len - nl; i++)
    if (memcmp(p + i, needle, nl) == 0)
      return true;
  return false;
}

static void update_led_state(conv_state_t state) {
  (void)state; // LED animation task reads s_conv_state directly
}

static volatile bool s_flush_requested = false;
static volatile bool s_clean_mn_on_speaking = false;

// Drops everything queued for playback safely via audio_playback_task (single-consumer ringbuffer).
static void flush_playback_ringbuffer(void) {
  s_is_prebuffering = true;
  s_turn_complete = false;
  s_end_conversation_after_playback = false;
  s_status_only_after_playback = false;
  s_has_odd_byte = false;
  s_playback_ended_time_ms = now_ms();
  s_flush_requested = true;
}

// maybe_send_pending_interrupt moved below

static bool pending_interrupt = false;
static volatile bool s_is_interrupting = false;
static char pending_reason[32] = {0};
static void maybe_send_pending_interrupt(void);
// KWS (keyword spotting) disabled – removed unused variables
// -----------------------------------------------------------------------------
// Barge-In / Interruption Handler
// Stops active speaker playback immediately, switches state back to LISTENING,
// and queues a JSON {"type":"interrupt"} message so the backend/Gemini stops
// generating the current reply.
// -----------------------------------------------------------------------------
static int64_t s_last_interrupt_time_ms = 0; // Timestamp of last interrupt (500 ms debounce)
static void request_interruption_internal(const char *reason, bool notify_server) {
  int64_t now = now_ms();
  // No active reply to interrupt if we're already idle in STANDBY
  if (s_conv_state == CONV_STATE_STANDBY) {
    ESP_LOGI(TAG, "⏹️ Interrupt ignored – already standby");
    return;
  }
  // Ignore duplicate interrupt triggers within 500 ms (debounce)
  if (now - s_last_interrupt_time_ms < 500) {
    ESP_LOGI(TAG, "⏹️ Interrupt already in flight, skipping duplicate");
    return;
  }
  s_last_interrupt_time_ms = now;
  ESP_LOGI(TAG, "⏹️ Interrupt requested (%s)", reason);
  // 1) Set interrupting flag only if we initiated the interrupt (avoid dropping
  //    the fresh reply when Gemini Live already switched turns via "interrupted")
  if (notify_server) {
    s_is_interrupting = true;
  }
  // 2) Signal audio_playback_task to flush the ring buffer safely on its own thread
  flush_playback_ringbuffer();
  s_playback_ctx.is_playing = false;
  // 3) Switch conversation state + LEDs back to LISTENING so the user can speak
  s_conv_state = CONV_STATE_LISTENING;
  s_last_speech_time_ms = now;
  update_led_state(CONV_STATE_LISTENING);
  // 4) Queue the WebSocket interrupt notification only when initiated locally
  if (notify_server) {
    pending_interrupt = true;
    strncpy(pending_reason, reason, sizeof(pending_reason) - 1);
    maybe_send_pending_interrupt();
  }
}

static void request_interruption(const char *reason) {
  request_interruption_internal(reason, true);
}

// ==========================================================
// 🎨 MASTER LED CONFIGURATION
// ==========================================================
// ALL LED colors, speeds, and brightness are in "led_config.h".
// Open that single file to change ANY color hex code.
// ==========================================================
#include "led_config.h"

// ==========================================================
// LED ANIMATION (3 centre LEDs: 2, 3, 4) — runs on Core 0 @ 20 fps
// ==========================================================
static inline void set_center(uint8_t r, uint8_t g, uint8_t b) {
  rgb_led_set_pixel(2, r, g, b);
  rgb_led_set_pixel(3, r, g, b);
  rgb_led_set_pixel(4, r, g, b);
}

// Apply a hex color with a brightness multiplier (0.0 – 1.0), swapping R/G for GRB LED strip
static inline void set_center_hex(uint32_t hex_color, float brightness) {
  set_center((uint8_t)(HEX_G(hex_color) * brightness),
             (uint8_t)(HEX_R(hex_color) * brightness),
             (uint8_t)(HEX_B(hex_color) * brightness));
}

// Breathing effect: smoothly oscillates between LED_BRIGHTNESS_MIN and LED_BRIGHTNESS_MAX
static inline float breathing(uint32_t step, float speed) {
  return LED_BRIGHTNESS_MIN +
         (LED_BRIGHTNESS_MAX - LED_BRIGHTNESS_MIN) *
         (1.0f + sinf(step * speed)) / 2.0f;
}

static void enter_sleep_mode(const char *reason);
static void exit_sleep_mode(const char *reason);

static void start_sleep_countdown(const char *reason) {
  if (s_ws_sleep || s_conv_state == CONV_STATE_SLEEP || s_sleep_countdown_active) {
    return;
  }
  snprintf(s_sleep_countdown_reason, sizeof(s_sleep_countdown_reason), "%s",
           reason ? reason : "inactivity");
  s_sleep_countdown_start_ms = now_ms();
  s_sleep_countdown_active = true;
  ESP_LOGI(TAG, "🌙 Starting 7->1 LED sleep countdown (%s)...", s_sleep_countdown_reason);
}

static void cancel_sleep_countdown(void) {
  if (s_sleep_countdown_active) {
    s_sleep_countdown_active = false;
    ESP_LOGI(TAG, "☀️ Sleep countdown cancelled; staying awake.");
  }
}

static void led_animation_task(void *pvParameters) {
  uint32_t step = 0;
  while (1) {
    if (!s_boot_anim_done) {
      vTaskDelay(pdMS_TO_TICKS(50));
      continue;
    }
    uint64_t t = now_ms();
    if (captive_portal_is_active()) {
      // Solid Blue LED indicator while SoftAP Captive Portal is active
      rgb_led_clear();
      for (int i = 0; i < 7; i++) {
        rgb_led_set_pixel(i, 0, 80, 200); // Vibrant Setup Blue
      }
      rgb_led_refresh();
      vTaskDelay(pdMS_TO_TICKS(100));
      continue;
    }

    if (t < s_vol_overlay_until_ms) {
      rgb_led_set_vu_meter(s_vol_overlay_level);
    } else if (s_sleep_countdown_active) {
      // 7 -> 6 -> 5 -> 4 -> 3 -> 2 -> 1 LED countdown (400ms per step = 2.8s)
      int64_t elapsed = (int64_t)t - s_sleep_countdown_start_ms;
      if (elapsed >= 2800) {
        s_sleep_countdown_active = false;
        enter_sleep_mode(s_sleep_countdown_reason);
        rgb_led_clear();
        rgb_led_set_pixel(3, (uint8_t)(HEX_G(LED_COLOR_SLEEP) * 0.12f),
                             (uint8_t)(HEX_R(LED_COLOR_SLEEP) * 0.12f),
                             (uint8_t)(HEX_B(LED_COLOR_SLEEP) * 0.12f));
        rgb_led_refresh();
      } else {
        int leds_on = 7 - (int)(elapsed / 400);
        if (leds_on < 1) leds_on = 1;
        float fade = 0.15f + 0.55f * ((float)leds_on / 7.0f);
        rgb_led_clear();
        for (int i = 0; i < leds_on; i++) {
          rgb_led_set_pixel(i, (uint8_t)(HEX_G(LED_COLOR_SLEEP) * fade),
                               (uint8_t)(HEX_R(LED_COLOR_SLEEP) * fade),
                               (uint8_t)(HEX_B(LED_COLOR_SLEEP) * fade));
        }
        rgb_led_refresh();
      }
    } else if (s_ws_sleep || s_conv_state == CONV_STATE_SLEEP) {
      // Sleep mode: only 1 faint center LED stays lit
      rgb_led_clear();
      rgb_led_set_pixel(3, (uint8_t)(HEX_G(LED_COLOR_SLEEP) * 0.12f),
                           (uint8_t)(HEX_R(LED_COLOR_SLEEP) * 0.12f),
                           (uint8_t)(HEX_B(LED_COLOR_SLEEP) * 0.12f));
      rgb_led_refresh();
    } else if (!s_ws_connected) {
      rgb_led_clear();
      set_center_hex(LED_COLOR_DISCONNECTED, breathing(step, LED_ANIM_DISCONN_SPEED));
      rgb_led_refresh();
    } else {
      rgb_led_clear();
      switch (s_conv_state) {
      case CONV_STATE_SLEEP:
        set_center_hex(LED_COLOR_SLEEP, breathing(step, LED_ANIM_SLEEP_SPEED));
        break;
      case CONV_STATE_STANDBY:
        set_center_hex(LED_COLOR_STANDBY, breathing(step, LED_ANIM_STANDBY_SPEED));
        break;
      case CONV_STATE_LISTENING:
        set_center_hex(LED_COLOR_LISTENING, breathing(step, LED_ANIM_LISTEN_SPEED));
        break;
      case CONV_STATE_THINKING:
        set_center_hex(LED_COLOR_THINKING, breathing(step, LED_ANIM_THINK_SPEED));
        break;
      case CONV_STATE_SPEAKING: {
        // Wave effect: each LED has a phase offset for a ripple look
        float w2 = breathing(step, LED_ANIM_SPEAK_SPEED);
        float w3 = LED_BRIGHTNESS_MIN + (LED_BRIGHTNESS_MAX - LED_BRIGHTNESS_MIN) *
                   (1.0f + sinf(step * LED_ANIM_SPEAK_SPEED + 1.0f)) / 2.0f;
        float w4 = LED_BRIGHTNESS_MIN + (LED_BRIGHTNESS_MAX - LED_BRIGHTNESS_MIN) *
                   (1.0f + sinf(step * LED_ANIM_SPEAK_SPEED + 2.0f)) / 2.0f;
        rgb_led_set_pixel(2, (uint8_t)(HEX_G(LED_COLOR_SPEAKING) * w2),
                             (uint8_t)(HEX_R(LED_COLOR_SPEAKING) * w2),
                             (uint8_t)(HEX_B(LED_COLOR_SPEAKING) * w2));
        rgb_led_set_pixel(3, (uint8_t)(HEX_G(LED_COLOR_SPEAKING) * w3),
                             (uint8_t)(HEX_R(LED_COLOR_SPEAKING) * w3),
                             (uint8_t)(HEX_B(LED_COLOR_SPEAKING) * w3));
        rgb_led_set_pixel(4, (uint8_t)(HEX_G(LED_COLOR_SPEAKING) * w4),
                             (uint8_t)(HEX_R(LED_COLOR_SPEAKING) * w4),
                             (uint8_t)(HEX_B(LED_COLOR_SPEAKING) * w4));
        break;
      }
      }
      rgb_led_refresh();
    }
    step++;
    vTaskDelay(pdMS_TO_TICKS(50));
  }
}

// ==========================================================
// PLAYBACK TASK (Core 1)
// ==========================================================
static void finish_playback(void) {
  static const uint8_t zero_silence[1024] = {0};
  if (s_playback_ctx.play_dev)
    esp_codec_dev_write(s_playback_ctx.play_dev, (void *)zero_silence,
                        sizeof(zero_silence));
  s_playback_ctx.is_playing = false;
  s_is_prebuffering = true;
  s_turn_complete = false;
  s_aec_ref_reset = true;
  bool status_only = s_status_only_after_playback;
  s_status_only_after_playback = false;
  bool end_conversation = s_end_conversation_after_playback;
  s_end_conversation_after_playback = false;
  if (s_is_interrupting || s_flush_requested ||
      s_conv_state == CONV_STATE_LISTENING) {
    return;
  }
  s_playback_ended_time_ms = now_ms();
  if (end_conversation) {
    s_conv_state = CONV_STATE_STANDBY;
    s_last_speech_time_ms = now_ms();
    start_sleep_countdown("doctor goodbye sign-off");
    ESP_LOGI(TAG, "🗣️ Goodbye playback finished. Starting 7->1 sleep countdown.");
    return;
  }
  if (s_conv_state == CONV_STATE_SPEAKING) {
    s_conv_state = status_only ? CONV_STATE_THINKING : CONV_STATE_LISTENING;
    s_last_speech_time_ms = now_ms();
    update_led_state(s_conv_state);
    if (status_only)
      ESP_LOGI(TAG,
               "ℹ️ Status update finished. Still waiting for the result.");
    else
      ESP_LOGI(
          TAG,
          "🗣️ Assistant finished speaking. Ready for the next question.");
  }
}

// -----------------------------------------------------------------------------
// Audio Playback Task (Ring Buffer Consumer)
// Runs in a dedicated FreeRTOS task. It drains 16-bit PCM audio bytes from
// `s_audio_play_rb` and writes them to the I2S speaker codec (`play_dev`).
// Because FreeRTOS Ringbuffer only allows ONE consumer safely without external
// locking, ALL dequeuing and flushing of `s_audio_play_rb` happens right here.
// -----------------------------------------------------------------------------
static void audio_playback_task(void *pvParameters) {
  int stall_ms = 0; // Tracks how long we've waited mid-reply for more audio

  while (1) {
    // 1) Handle a pending flush request (e.g., user barged in or new turn started).
    // Only this consumer task touches xRingbufferReceive, preventing race conditions.
    if (s_flush_requested) {
      s_flush_requested = false; // Acknowledge the flush request
      if (s_audio_play_rb) {
        size_t sz = 0;
        uint8_t *it;
        // Apply a smooth 10 ms (160-sample) linear fade-out on the first queued chunk to prevent DAC clicks
        if ((it = (uint8_t *)xRingbufferReceive(s_audio_play_rb, &sz, 0)) != NULL) {
          if (s_playback_ctx.play_dev && sz >= sizeof(int16_t)) {
            size_t samples = sz / sizeof(int16_t);
            size_t fade_n = samples < 160 ? samples : 160;
            int16_t fade_buf[160];
            const int16_t *src = (const int16_t *)it;
            for (size_t fi = 0; fi < fade_n; fi++) {
              float gain = 1.0f - ((float)fi / (float)fade_n);
              fade_buf[fi] = (int16_t)((float)src[fi] * gain);
            }
            esp_codec_dev_write(s_playback_ctx.play_dev, fade_buf, (int)(fade_n * sizeof(int16_t)));
          }
          buffered_sub(sz);
          vRingbufferReturnItem(s_audio_play_rb, (void *)it);
        }
        // Drain every remaining queued item until the ring buffer is completely empty (0 timeout = non-blocking)
        while ((it = (uint8_t *)xRingbufferReceive(s_audio_play_rb, &sz, 0)) != NULL) {
          buffered_sub(sz);                           // Subtract these bytes from our atomic counter
          vRingbufferReturnItem(s_audio_play_rb, (void *)it); // Free the slot back to the ring buffer
        }
      }
      if (s_aec_ref_rb) {
        size_t rsz = 0;
        uint8_t *rit;
        while ((rit = (uint8_t *)xRingbufferReceive(s_aec_ref_rb, &rsz, 0)) != NULL) {
          vRingbufferReturnItem(s_aec_ref_rb, (void *)rit);
        }
      }
      s_aec_ref_reset = true;
      stall_ms = 0; // Reset stall timer after clearing old audio
    }

    // 2) (Re)buffering phase: absorb Wi-Fi jitter before starting or after an underrun
    if (s_is_prebuffering) {
      size_t buffered = buffered_get(); // Read total bytes currently sitting in the ring buffer
      bool have = buffered > 0;         // True if at least 1 byte is waiting
      // If no new audio arrived for PLAYBACK_TAIL_FLUSH_MS, play whatever tail bytes remain
      bool stale =
          have && ((now_ms() - s_last_audio_rx_ms) > PLAYBACK_TAIL_FLUSH_MS);
      // At start of reply: wait for full 200ms cushion (6400B).
      // Mid-reply recovery: resume immediately as soon as a chunk arrives (>=1024B).
      size_t threshold = s_playback_ctx.is_playing ? 1024 : PLAYBACK_PREBUFFER_BYTES;
      if (buffered >= threshold ||
          (have && (s_turn_complete || stale))) {
        s_is_prebuffering = false; // Enough audio buffered (or reply finished); start playing
      } else {
        if (s_playback_ctx.is_playing) { // Waiting for more audio mid-turn
          stall_ms += 10;                // Count 10 ms per loop iteration
          // If server said turn is done, or we waited too long, end playback cleanly
          if (s_turn_complete || stall_ms >= PLAYBACK_STALL_TIMEOUT_MS) {
            finish_playback();
            stall_ms = 0;
          }
        }
        vTaskDelay(pdMS_TO_TICKS(10)); // Sleep 10 ms before re-checking buffer level
        continue;                      // Skip reading from ring buffer until prebuffer is ready
      }
    }

    // 3) Read the next chunk of PCM audio from the ring buffer
    size_t item_size = 0;
    // Wait up to 100 ms (matched to 31bb570) so normal packet arrival never triggers a false underrun
    uint8_t *item = (uint8_t *)xRingbufferReceive(s_audio_play_rb, &item_size,
                                                  pdMS_TO_TICKS(100));

    if (item != NULL) {
      if (s_flush_requested || s_is_interrupting) {
        buffered_sub(item_size);
        vRingbufferReturnItem(s_audio_play_rb, (void *)item);
        s_flush_requested = true;
        continue;
      }
      size_t raw_size = item_size;     // Save exact allocated size so buffered_sub stays accurate
      item_size &= ~(size_t)1;         // Force even byte count (16-bit PCM = 2 bytes per sample)
      if (item_size > 0) {
        stall_ms = 0;                  // Reset stall timer because we got valid audio
        s_playback_ctx.is_playing = true; // Mark playback as active
        // Transition state from LISTENING/THINKING -> SPEAKING on first audio chunk
        if (s_conv_state == CONV_STATE_LISTENING ||
            s_conv_state == CONV_STATE_THINKING) {
          s_clean_mn_on_speaking = true;
          s_conv_state = CONV_STATE_SPEAKING;
          update_led_state(CONV_STATE_SPEAKING); // Turn LEDs to speaking color
        }
        // Send PCM samples in 512-byte (16 ms) slices so s_flush_requested stops audio
        // immediately on barge-in and s_aec_ref_rb stays tightly aligned with I2S DMA.
        if (s_playback_ctx.play_dev) {
          size_t played = 0;
          while (played < item_size) {
            if (s_flush_requested || s_is_interrupting) {
              break;
            }
            size_t slice = item_size - played;
            if (slice > 512) {
              slice = 512;
            }
            if (s_aec_ref_rb) {
              xRingbufferSend(s_aec_ref_rb, (const void *)(item + played), slice, 0);
            }
            esp_codec_dev_write(s_playback_ctx.play_dev, (void *)(item + played), slice);
            played += slice;
          }
          s_playback_ctx.total_audio_read += played; // Track total bytes played this turn
        }
      }
      buffered_sub(raw_size);                         // Decrement atomic byte counter
      vRingbufferReturnItem(s_audio_play_rb, (void *)item); // Return ring buffer memory to FreeRTOS
    } else if (s_playback_ctx.is_playing) {
      // Ring is empty right now (timed out after 100 ms with no new audio).
      if (s_turn_complete) {
        finish_playback(); // real end of the reply
        stall_ms = 0;
      } else {
        s_is_prebuffering =
            true; // underrun / tool-call gap: rebuffer instead of stuttering
      }
    }
  }
}

// ==========================================================
// WEBSOCKET
// ==========================================================
// -----------------------------------------------------------------------------
// Ring Buffer Producer: rb_push() & enqueue_audio()
// Called by the WebSocket event handler when audio arrives from the server.
// `rb_push()` writes an aligned chunk into the FreeRTOS ring buffer;
// `enqueue_audio()` guarantees every queued item has an even number of bytes
// (since 16-bit PCM audio requires 2 bytes per sample).
// -----------------------------------------------------------------------------
static void rb_push(const uint8_t *p, size_t n) {
  // Try to copy `n` bytes into the ring buffer, waiting up to 200 ms if full
  if (xRingbufferSend(s_audio_play_rb, p, n, pdMS_TO_TICKS(200)) == pdTRUE) {
    buffered_add(n); // Update atomic counter so prebuffer logic sees the new bytes
  } else {
    // Ring buffer stayed full for 200 ms — drop this chunk and log a warning
    s_dropped_bytes += n;
    ESP_LOGW(TAG, "Playback ring full — dropped %u bytes (total %u)",
             (unsigned)n, (unsigned)s_dropped_bytes);
  }
}

static void enqueue_audio(const uint8_t *p, size_t n) {
  if (n == 0)
    return;
  // If the previous network chunk ended with an odd leftover byte, pair it with p[0]
  if (s_has_odd_byte) {
    uint8_t pair[2] = {s_odd_byte, p[0]}; // Complete the 16-bit sample
    rb_push(pair, 2);                     // Push the 2-byte sample into the ring buffer
    p++;                                  // Advance pointer past the consumed first byte
    n--;                                  // One fewer byte remaining
    s_has_odd_byte = false;               // Leftover byte has now been paired
  }
  // If the remaining byte count is still odd, hold back the last byte until next chunk
  if (n & 1) {
    s_odd_byte = p[n - 1];
    s_has_odd_byte = true;
    n--;
  }
  // Push the even-aligned body into the ring buffer
  if (n)
    rb_push(p, n);
}

// -----------------------------------------------------------------------------
// WebSocket Event Handler (Network Producer)
// Runs whenever the persistent WebSocket connects, disconnects, or receives data:
//   - OpCode 0x01 (Text/JSON): handles session_ready (ADPCM negotiation),
//     set_volume (remote dashboard volume), turn_complete, conversation_end.
//   - OpCode 0x02/0x00 (Binary Audio): decodes IMA-ADPCM (if negotiated) to
//     16-bit PCM and pushes it into `s_audio_play_rb` for speaker playback.
// -----------------------------------------------------------------------------
static void websocket_event_handler(void *handler_args, esp_event_base_t base,
                                    int32_t event_id, void *event_data) {
  esp_websocket_event_data_t *data = (esp_websocket_event_data_t *)event_data;

  switch (event_id) {
  case WEBSOCKET_EVENT_CONNECTED:
    s_ws_connected = true;
    s_session_ready = false;
    s_use_adpcm = false;
    s_mic_adpcm_state.valprev = 0;
    s_mic_adpcm_state.index = 0;
    s_ws_connected_ms = now_ms();
    s_has_odd_byte = false;
    ESP_LOGI(TAG, "⚡ Persistent WebSocket connected to relay server");
    if (!s_boot_anim_done) // never fight the LED task once it is running
      rgb_led_set_all_hex(LED_COLOR_RELAY_CONNECTED);
    // Attempt to send any pending interrupt now that the socket is up
    maybe_send_pending_interrupt();
    break;

  case WEBSOCKET_EVENT_DISCONNECTED:
    if (s_ws_connected)
      ESP_LOGW(TAG, "⚡ WebSocket disconnected");
    s_ws_connected = false;
    s_ws_start_ms = 0;
    s_session_ready = false;
    s_use_adpcm = false;
    if (s_conv_state != CONV_STATE_STANDBY &&
        s_conv_state != CONV_STATE_SLEEP && !s_ws_sleep) {
      // Server-side conversation context is gone; start clean on next voice
      // activity.
      s_conv_state = CONV_STATE_STANDBY;
      flush_playback_ringbuffer();
    }
    break;

  case WEBSOCKET_EVENT_DATA:
    if (data->op_code == 0x01) { // text/JSON
      ESP_LOGI(TAG, "📩 WS: %.*s", data->data_len, data->data_ptr);
      if (payload_contains(data->data_ptr, data->data_len, "set_volume")) {
        const char *vptr = strstr(data->data_ptr, "\"volume\"");
        if (vptr) {
          int v = 0;
          if (sscanf(vptr, "\"volume\":%d", &v) >= 1 || sscanf(vptr, "\"volume\": %d", &v) >= 1) {
            if (v < 0) v = 0;
            if (v > 100) v = 100;
            bsp_board_set_volume(v);
            show_volume(v);
            ESP_LOGI(TAG, "🔊 [HARDWARE_VOLUME] Volume remotely updated via Dashboard to: %d%%", v);
          }
        }
      }
      if (payload_contains(data->data_ptr, data->data_len, "session_ready")) {
        s_session_ready = true;
        s_use_adpcm = payload_contains(data->data_ptr, data->data_len, "\"adpcm\"");
        s_mic_adpcm_state.valprev = 0;
        s_mic_adpcm_state.index = 0;
        ESP_LOGI(TAG, "🔓 [YSPEAK_GATE] Received session_ready (codec=%s)! Mic audio streaming unlocked.",
                 s_use_adpcm ? "IMA-ADPCM" : "PCM");
      }
      if (payload_contains(data->data_ptr, data->data_len,
                           "status_audio_end")) {
        s_status_only_after_playback = true;
        s_turn_complete = true;
        if (buffered_get() == 0 && !s_playback_ctx.is_playing)
          s_status_only_after_playback = false;
      }
      if (payload_contains(data->data_ptr, data->data_len, "conversation_end"))
        s_end_conversation_after_playback = true;
      if (payload_contains(data->data_ptr, data->data_len, "interrupt_ack")) {
        s_is_interrupting = false;
        ESP_LOGI(TAG, "✅ [BARGE-IN] Received interrupt_ack TCP fence");
      }
      if (payload_contains(data->data_ptr, data->data_len, "turn_complete")) {
        if (s_is_interrupting && (now_ms() - s_last_interrupt_time_ms) < 1000) {
          break; // ignore suppressed turn_complete from the interrupted turn
        }
        s_turn_complete = true;
        if (s_conv_state == CONV_STATE_THINKING) {
          // No audio means playback cannot transition the state later.
          bool end_conversation = s_end_conversation_after_playback &&
                                  buffered_get() == 0 &&
                                  !s_playback_ctx.is_playing;
          if (end_conversation) {
            s_end_conversation_after_playback = false;
            start_sleep_countdown("doctor goodbye (no audio)");
            ESP_LOGI(TAG, "⚡ Sign-off complete. Starting 7->1 sleep countdown.");
          } else {
            cancel_sleep_countdown();
        s_conv_state = CONV_STATE_LISTENING;
            s_last_speech_time_ms = now_ms();
            update_led_state(s_conv_state);
            ESP_LOGI(TAG, "⚡ Turn complete (no audio). Listening again.");
          }
        }
      }
    } else if ((data->op_code == 0x02 || data->op_code == 0x00) &&
               data->data_len > 0 && s_audio_play_rb) {
      if (s_conv_state == CONV_STATE_STANDBY)
        break; // user stopped the session; discard the rest of the reply
      if (s_is_interrupting) {
        if ((now_ms() - s_last_interrupt_time_ms) < 1000)
          break; // discard leftover in-flight chunks until interrupt_ack or 1000 ms fallback
        s_is_interrupting = false;
      }
      // A turn_complete left over from a turn that never played audio is stale.
      if (s_turn_complete && !s_playback_ctx.is_playing && buffered_get() == 0)
        s_turn_complete = false;
      s_last_audio_rx_ms = now_ms();
      // NOTE: do NOT update s_last_speech_time_ms here. Incoming audio must
      // not reset the THINKING-state timeout — if the ring overflows and audio
      // keeps arriving, the device would stay stuck in THINKING forever.
      // s_last_speech_time_ms is owned by the mic / utterance path only.
      if (s_use_adpcm && data->data_len > 4) {
        static int16_t s_adpcm_rx_pcm[4096];
        size_t max_in = (sizeof(s_adpcm_rx_pcm) / sizeof(int16_t)) / 2 + 4;
        if ((size_t)data->data_len <= max_in) {
          size_t n_samp = adpcm_decode_packet((const uint8_t *)data->data_ptr,
                                              (size_t)data->data_len, s_adpcm_rx_pcm);
          if (n_samp > 0) {
            enqueue_audio((const uint8_t *)s_adpcm_rx_pcm, n_samp * sizeof(int16_t));
          }
        } else {
          ESP_LOGW(TAG, "ADPCM RX packet too large (%d bytes); dropping", data->data_len);
        }
      } else {
        enqueue_audio((const uint8_t *)data->data_ptr, (size_t)data->data_len);
      }
    }
    break;
  }
}

typedef struct {
  char *buf;
  int max_len;
  int cur_len;
} lookup_resp_t;

static esp_err_t lookup_http_event_handler(esp_http_client_event_t *evt) {
  if (evt->event_id == HTTP_EVENT_ON_DATA) {
    lookup_resp_t *resp = (lookup_resp_t *)evt->user_data;
    if (resp && resp->buf) {
      int to_copy = evt->data_len;
      if (resp->cur_len + to_copy >= resp->max_len) {
        to_copy = resp->max_len - resp->cur_len - 1;
      }
      if (to_copy > 0) {
        memcpy(resp->buf + resp->cur_len, evt->data, to_copy);
        resp->cur_len += to_copy;
        resp->buf[resp->cur_len] = '\0';
      }
    }
  }
  return ESP_OK;
}

// -----------------------------------------------------------------------------
// Device Lookup Task (runs once after Wi-Fi connects)
// Asks the YHealth backend API which doctor or patient owns this speaker
// (`device_id` + `mac_address`) and saves the returned `role` and `role_id`
// into NVS flash so future boots already know who is assigned.
// -----------------------------------------------------------------------------
static void device_lookup_task(void *pvParameters) {
  if (s_device_lookup_done) {
    vTaskDelete(NULL);
    return;
  }

  char post_data[256];
  // Format device_id to 6 digits for database compatibility (e.g. SPK-1 -> SPK-000001)
  char api_dev_id[32] = {0};
  unsigned long id_num = 0;
  if (sscanf(s_device_id, "SPK-%lu", &id_num) == 1 || sscanf(s_device_id, "spk-%lu", &id_num) == 1) {
    snprintf(api_dev_id, sizeof(api_dev_id), "SPK-%06lu", id_num);
  } else {
    strncpy(api_dev_id, s_device_id, sizeof(api_dev_id) - 1);
  }

  snprintf(post_data, sizeof(post_data),
           "{\"device_id\":\"%s\",\"mac_address\":\"%s\"}",
           api_dev_id, s_mac_str);

  // Buffer where lookup_http_event_handler() collects the HTTP JSON response
  char response_buffer[2048] = {0};
  lookup_resp_t resp = {
      .buf = response_buffer,
      .max_len = sizeof(response_buffer),
      .cur_len = 0,
  };

  esp_http_client_config_t config = {
      .url = "https://b1.y-health.in/api/hardware/device-lookup",
      .method = HTTP_METHOD_POST,
      .timeout_ms = 8000,
      .crt_bundle_attach = esp_crt_bundle_attach,
      .event_handler = lookup_http_event_handler,
      .user_data = &resp,
      .buffer_size = 2048,
      .buffer_size_tx = 1024,
  };

  esp_http_client_handle_t client = esp_http_client_init(&config);
  if (!client) {
    ESP_LOGE(TAG, "Failed to initialize HTTP client for device lookup");
    s_device_lookup_done = true;
    vTaskDelete(NULL);
    return;
  }

  esp_http_client_set_header(client, "Content-Type", "application/json");
  esp_http_client_set_header(client, "x-api-key",
      "KHzGy8Q68DI2r663OsLmWTPYYJtRL3fquxIuEDi6lSnxpyW9Too5TImJ2npwzJFgEc2306UDECCB61IyPqgcBvZErNScKaJsDV125K6M9RbYwrsvUjB0Bl1AJtPE1zzR");
  #ifdef CONFIG_SPEAKER_TOKEN
  esp_http_client_set_header(client, "Authorization", "Bearer " CONFIG_SPEAKER_TOKEN);
  #else
  esp_http_client_set_header(client, "Authorization", "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJfaWQiOiI2NzU2YTliMWE0YmQyYTQyMzUwZDMyNzMiLCJlbWFpbCI6Imxpc2hhQGdtYWlsLmNvbSIsInJvbGUiOiJBZG1pbiIsInNlc3Npb25faWQiOiI2MjU4MTdiOC1hNzQ3LTRiODEtYTA3Ni0yYjI3MGQwN2E4NDkiLCJ0eXBlIjoiYWNjZXNzIiwiaWF0IjoxNzk1NDM3NjE2LCJleHAiOjE3OTU0NDEyMTZ9.WxnyPYkUyEU8lWTTOZ3zU0qm-2mN4slyB5bt5eq6OR8");
  #endif

  esp_http_client_set_post_field(client, post_data, strlen(post_data));

  ESP_LOGI(TAG, "🔍 [DEVICE_LOOKUP] Querying API: %s with ID='%s' MAC='%s'...",
           config.url, api_dev_id, s_mac_str);

  esp_err_t err = esp_http_client_perform(client);
  if (err == ESP_OK) {
    int status_code = esp_http_client_get_status_code(client);
    ESP_LOGI(TAG, "🔍 [DEVICE_LOOKUP] Status: %d", status_code);

    if (status_code == 200 && resp.cur_len > 0) {
      ESP_LOGI(TAG, "🔍 [DEVICE_LOOKUP] Response: %s", response_buffer);

      cJSON *root = cJSON_Parse(response_buffer);
      if (root) {
        cJSON *data_obj = cJSON_GetObjectItem(root, "data");
        if (!data_obj) data_obj = root;

        cJSON *role_item = cJSON_GetObjectItem(data_obj, "user_role");
        if (!role_item) role_item = cJSON_GetObjectItem(data_obj, "role");
        if (!role_item) role_item = cJSON_GetObjectItem(data_obj, "user_type");

        cJSON *id_item = cJSON_GetObjectItem(data_obj, "user_id");
        if (!id_item) id_item = cJSON_GetObjectItem(data_obj, "role_id");
        if (!id_item) id_item = cJSON_GetObjectItem(data_obj, "doctor_id");
        if (!id_item) id_item = cJSON_GetObjectItem(data_obj, "patient_id");
        if (!id_item) id_item = cJSON_GetObjectItem(data_obj, "id");
        if (!id_item) id_item = cJSON_GetObjectItem(data_obj, "user_ref");

        if (role_item && cJSON_IsString(role_item) && id_item) {
          const char *r_str = role_item->valuestring;
          const char *id_str = cJSON_IsString(id_item) ? id_item->valuestring : "";

          if (strlen(r_str) > 0 && strlen(id_str) > 0) {
            strncpy(s_nvs_role, r_str, sizeof(s_nvs_role) - 1);
            strncpy(s_nvs_role_id, id_str, sizeof(s_nvs_role_id) - 1);
            s_has_nvs_role = true;

            nvs_handle_t h;
            if (nvs_open("storage", NVS_READWRITE, &h) == ESP_OK) {
              nvs_set_str(h, "role", s_nvs_role);
              nvs_set_str(h, "role_id", s_nvs_role_id);
              nvs_commit(h);
              nvs_close(h);
              ESP_LOGI(TAG, "💾 [DEVICE_LOOKUP] Saved Role='%s' Role_ID='%s' into NVS!",
                       s_nvs_role, s_nvs_role_id);
            }
          }
        }
        cJSON_Delete(root);
      }
      s_device_lookup_done = true;
    } else if (status_code == 404) {
      ESP_LOGW(TAG, "⚠️ [DEVICE_LOOKUP] Device '%s' (%s) not registered yet (HTTP 404).",
               s_device_id, s_mac_str);
      s_device_lookup_done = true;
    }
  } else {
    ESP_LOGW(TAG, "⚠️ [DEVICE_LOOKUP] HTTP request failed: %s", esp_err_to_name(err));
  }

  esp_http_client_cleanup(client);
  vTaskDelete(NULL);
}

static void query_device_lookup(void) {
  if (s_device_lookup_done) return;
  // Spawn in dedicated task with 8KB stack so it never overflows main task stack
  xTaskCreate(device_lookup_task, "dev_lookup_task", 8192, NULL, 5, NULL);
}

static esp_err_t ensure_websocket_connected(ws_playback_ctx_t *ctx) {
  if (captive_portal_is_active())
    return ESP_ERR_INVALID_STATE;

  if (s_ws_connected && s_persistent_ws_client &&
      esp_websocket_client_is_connected(s_persistent_ws_client))
    return ESP_OK;

  query_device_lookup();

  // Wait up to 3s for device_lookup_task to finish so the fresh role from cloud is used
  int wait_cycles = 0;
  while (!s_device_lookup_done && wait_cycles < 30) {
    vTaskDelay(pdMS_TO_TICKS(100));
    wait_cycles++;
  }

  if (!s_ws_connect_mutex ||
      xSemaphoreTake(s_ws_connect_mutex, pdMS_TO_TICKS(10000)) != pdTRUE) {
    ESP_LOGW(TAG, "Timed out waiting for WebSocket reconnect lock.");
    return ESP_ERR_TIMEOUT;
  }

  // Another task may have restored the connection while this task waited.
  if (s_ws_connected && s_persistent_ws_client &&
      esp_websocket_client_is_connected(s_persistent_ws_client)) {
    xSemaphoreGive(s_ws_connect_mutex);
    return ESP_OK;
  }

  if (s_persistent_ws_client != NULL) {
    if (s_ws_connected &&
        esp_websocket_client_is_connected(s_persistent_ws_client)) {
      xSemaphoreGive(s_ws_connect_mutex);
      return ESP_OK;
    }
    // Do not kill a WebSocket client that is still completing its TLS handshake
    if (s_ws_start_ms > 0 && (now_ms() - s_ws_start_ms) < 8000) {
      xSemaphoreGive(s_ws_connect_mutex);
      return ESP_ERR_TIMEOUT;
    }

    // Safely stop and destroy the client without race condition with send tasks
    s_ws_connected = false;
    if (s_ws_send_mutex) {
      xSemaphoreTake(s_ws_send_mutex, pdMS_TO_TICKS(1000));
    }
    ESP_LOGI(TAG, "Cleaning up inactive WebSocket client for immediate reconnect...");
    esp_websocket_client_stop(s_persistent_ws_client);
    esp_websocket_client_destroy(s_persistent_ws_client);
    s_persistent_ws_client = NULL;
    if (s_ws_send_mutex) {
      xSemaphoreGive(s_ws_send_mutex);
    }
  }

  wifi_ap_record_t ap_info = {0};
  int rssi = -50;
  char ssid[33] = "Unknown";
  if (esp_wifi_sta_get_ap_info(&ap_info) == ESP_OK) {
    rssi = ap_info.rssi;
    strncpy(ssid, (char *)ap_info.ssid, sizeof(ssid) - 1);
  }

  char ssid_enc[100] = "Unknown";
  {
    static const char hex[] = "0123456789ABCDEF";
    size_t j = 0;
    for (size_t i = 0; ssid[i] != '\0' && j + 4 < sizeof(ssid_enc); i++) {
      unsigned char c = (unsigned char)ssid[i];
      if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
          (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.' || c == '~') {
        ssid_enc[j++] = (char)c;
      } else {
        ssid_enc[j++] = '%';
        ssid_enc[j++] = hex[(c >> 4) & 0x0F];
        ssid_enc[j++] = hex[c & 0x0F];
      }
    }
    ssid_enc[j] = '\0';
  }

  char ws_url[512];
  const char *eff_host = s_has_nvs_server ? s_nvs_server_host : SERVER_IP;
  const char *eff_port = s_has_nvs_server ? s_nvs_server_port : SERVER_PORT;
  bool eff_tls = s_has_nvs_server ? s_nvs_server_tls :
#ifdef CONFIG_ASSISTANT_SERVER_USE_TLS
                 true;
#else
                 false;
#endif

  const char *eff_role = s_has_nvs_role ? s_nvs_role : "doctor";
  const char *eff_role_id = (s_has_nvs_role && strlen(s_nvs_role_id) > 0) ? s_nvs_role_id : s_device_id;

  if (eff_tls || strcmp(eff_port, "443") == 0) {
    snprintf(ws_url, sizeof(ws_url), "wss://%s/ws/live/%s?role=%s&role_id=%s&device_id=%s&mac=%s&rssi=%d&ssid=%s&codec=adpcm&aec=1",
             eff_host, eff_role_id, eff_role, eff_role_id, s_device_id, s_mac_str, rssi, ssid_enc);
  } else if (strlen(eff_port) == 0 || strcmp(eff_port, "80") == 0) {
    snprintf(ws_url, sizeof(ws_url), "ws://%s/ws/live/%s?role=%s&role_id=%s&device_id=%s&mac=%s&rssi=%d&ssid=%s&codec=adpcm&aec=1",
             eff_host, eff_role_id, eff_role, eff_role_id, s_device_id, s_mac_str, rssi, ssid_enc);
  } else {
    snprintf(ws_url, sizeof(ws_url), "ws://%s:%s/ws/live/%s?role=%s&role_id=%s&device_id=%s&mac=%s&rssi=%d&ssid=%s&codec=adpcm&aec=1",
             eff_host, eff_port, eff_role_id, eff_role, eff_role_id, s_device_id, s_mac_str, rssi, ssid_enc);
  }

  ESP_LOGI(TAG, "Connecting WebSocket: %s", ws_url);

  esp_websocket_client_config_t ws_cfg = {
      .uri = ws_url,
      .buffer_size = 32768,
      .reconnect_timeout_ms = 1500,
      .network_timeout_ms = 8000,
      .ping_interval_sec = 0,
      .pingpong_timeout_sec = 0,
      .crt_bundle_attach = esp_crt_bundle_attach,
      .skip_cert_common_name_check = false, // Must be false so SNI is sent for Cloudflare / TLS servers
      .headers = "ngrok-skip-browser-warning: 1\r\nUser-Agent: ESP32\r\n",
  };

  s_persistent_ws_client = esp_websocket_client_init(&ws_cfg);
  if (!s_persistent_ws_client) {
    ESP_LOGE(TAG, "Failed to allocate websocket client!");
    xSemaphoreGive(s_ws_connect_mutex);
    return ESP_FAIL;
  }
  esp_websocket_register_events(s_persistent_ws_client, WEBSOCKET_EVENT_ANY,
                                websocket_event_handler, (void *)ctx);

  s_ws_start_ms = now_ms();
  esp_err_t err = esp_websocket_client_start(s_persistent_ws_client);
  if (err != ESP_OK) {
    ESP_LOGE(TAG, "Failed to start WebSocket: %s", esp_err_to_name(err));
    if (s_ws_send_mutex) xSemaphoreTake(s_ws_send_mutex, pdMS_TO_TICKS(500));
    esp_websocket_client_destroy(s_persistent_ws_client);
    s_persistent_ws_client = NULL;
    s_ws_connected = false;
    if (s_ws_send_mutex) xSemaphoreGive(s_ws_send_mutex);
    xSemaphoreGive(s_ws_connect_mutex);
    return err;
  }
  // Allow up to 4.5 seconds for internet DNS and TLS handshake to complete cleanly
  for (int i = 0; !s_ws_connected && i < 300; i++)
    vTaskDelay(pdMS_TO_TICKS(15));
  esp_err_t result = (s_ws_connected && s_persistent_ws_client)
                         ? ESP_OK
                         : ESP_ERR_TIMEOUT;
  xSemaphoreGive(s_ws_connect_mutex);
  return result;
}

static inline bool ws_ready(void) {
  esp_websocket_client_handle_t client = s_persistent_ws_client;
  if (s_ws_sleep || !s_ws_connected || !client) return false;
  if (!esp_websocket_client_is_connected(client)) {
    s_ws_connected = false;
    s_session_ready = false;
    return false;
  }
  return true;
}

static int safe_ws_send_text(const char *text, int len, TickType_t timeout) {
  if (!ws_ready()) return -1;
  if (!s_ws_send_mutex || xSemaphoreTake(s_ws_send_mutex, timeout) != pdTRUE) return -1;
  int ret = -1;
  if (s_ws_connected && s_persistent_ws_client && esp_websocket_client_is_connected(s_persistent_ws_client)) {
    ret = esp_websocket_client_send_text(s_persistent_ws_client, text, len, timeout);
  } else {
    s_ws_connected = false;
    s_session_ready = false;
  }
  xSemaphoreGive(s_ws_send_mutex);
  return ret;
}

static int safe_ws_send_bin(const char *data, int len, TickType_t timeout) {
  if (!ws_ready()) return -1;
  if (!s_ws_send_mutex || xSemaphoreTake(s_ws_send_mutex, timeout) != pdTRUE) return -1;
  int ret = -1;
  if (s_ws_connected && s_persistent_ws_client && esp_websocket_client_is_connected(s_persistent_ws_client)) {
    ret = esp_websocket_client_send_bin(s_persistent_ws_client, data, len, timeout);
  } else {
    s_ws_connected = false;
    s_session_ready = false;
  }
  xSemaphoreGive(s_ws_send_mutex);
  return ret;
}

// -----------------------------------------------------------------------------
// Encode & Send Microphone Audio Chunk
// If the server negotiated IMA-ADPCM in `session_ready`, compresses 16-bit PCM
// ~4x smaller before sending over the WebSocket; otherwise sends raw PCM.
// -----------------------------------------------------------------------------
static int send_mic_audio_chunk(const void *pcm_data, size_t pcm_bytes, TickType_t timeout) {
  if (s_use_adpcm && pcm_bytes >= 4 && (pcm_bytes % 4 == 0) && pcm_bytes <= 4096) {
    uint8_t adpcm_buf[4 + 2048];
    size_t n_samples = pcm_bytes / sizeof(int16_t);
    size_t pkt_len = adpcm_encode_packet((const int16_t *)pcm_data, n_samples, adpcm_buf, &s_mic_adpcm_state);
    return safe_ws_send_bin((const char *)adpcm_buf, (int)pkt_len, timeout);
  }
  return safe_ws_send_bin((const char *)pcm_data, (int)pcm_bytes, timeout);
}

static void maybe_send_pending_interrupt(void) {
  if (!pending_interrupt)
    return;
  const char *interrupt = "{\"event\":\"interrupt\"}";
  int len = strlen(interrupt);
  // Try a few times, aborting if the WebSocket is not ready.
  for (int attempt = 0; attempt < 5; ++attempt) {
    if (!ws_ready()) {
      ESP_LOGW(TAG, "⏹️ WebSocket not ready – will retry on next reconnect");
      return; // keep pending_interrupt true so it will be retried later
    }
    int res = safe_ws_send_text(interrupt, len, pdMS_TO_TICKS(250));
    if (res >= 0) {
      ESP_LOGI(TAG, "📤 Pending interrupt sent successfully (%s)",
               pending_reason);
      pending_interrupt = false;
      return;
    }
    ESP_LOGW(TAG,
             "⏹️ Pending interrupt send failed (attempt %d err=%d), retrying",
             attempt + 1, res);
    vTaskDelay(pdMS_TO_TICKS(100)); // short back‑off before next attempt
  }
  ESP_LOGW(TAG, "⏹️ Giving up after retries – will retry on next reconnect");
}

// -----------------------------------------------------------------------------
// Sleep Mode Transitions (Power & Privacy Saving)
// `enter_sleep_mode`: notifies backend, closes WebSocket, flushes audio buffer,
// and waits locally for the wake word or SET button.
// `exit_sleep_mode`: wakes background WebSocket reconnect and enters LISTENING.
// -----------------------------------------------------------------------------
static void enter_sleep_mode(const char *reason) {
  ESP_LOGI(TAG,
           "🛑 Entering SLEEP mode (%s): notifying backend & entering local standby.",
           reason ? reason : "unspecified");
  s_ws_sleep = true;
  s_sleep_entered_ms = now_ms();
  s_conv_state = CONV_STATE_SLEEP;
  update_led_state(CONV_STATE_SLEEP);
  wakeword_reset();
  if (s_persistent_ws_client && s_ws_connected) {
    char sleep_msg[96];
    snprintf(sleep_msg, sizeof(sleep_msg), "{\"type\":\"device_sleep\",\"reason\":\"%s\"}", reason ? reason : "standby");
    safe_ws_send_text(sleep_msg, strlen(sleep_msg), pdMS_TO_TICKS(150));
    vTaskDelay(pdMS_TO_TICKS(150));
  }
  s_ws_connected = false;
  if (s_ws_send_mutex) {
    xSemaphoreTake(s_ws_send_mutex, pdMS_TO_TICKS(1000));
  }
  if (s_persistent_ws_client) {
    esp_websocket_client_stop(s_persistent_ws_client);
    esp_websocket_client_destroy(s_persistent_ws_client);
    s_persistent_ws_client = NULL;
  }
  if (s_ws_send_mutex) {
    xSemaphoreGive(s_ws_send_mutex);
  }
  flush_playback_ringbuffer();
}

static void exit_sleep_mode(const char *reason) {
  ESP_LOGI(TAG,
           "🟢 Exiting SLEEP mode (%s): triggering background WebSocket reconnect, switching to "
           "LISTENING.",
           reason);
  cancel_sleep_countdown();
  s_button_locked_sleep = false;
  s_ws_sleep = false;
  s_last_speech_time_ms = now_ms();
  s_conv_state = CONV_STATE_LISTENING;
  update_led_state(CONV_STATE_LISTENING);
  if (s_ws_maintenance_task_handle) {
    xTaskNotifyGive(s_ws_maintenance_task_handle);
  }
}

// Keep network recovery off the real-time microphone task. A reconnect can
// take seconds; doing it inline would stop mic capture and lose the rest of
// the doctor's utterance while the socket is being rebuilt.
static void websocket_maintenance_task(void *pvParameters) {
  int64_t last_warning_ms = 0;
  while (1) {
    if (captive_portal_is_active()) {
      vTaskDelay(pdMS_TO_TICKS(1500));
      continue;
    }

    if (s_ws_sleep || ws_ready()) {
      ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(2000));
      continue;
    }

    esp_err_t err = ensure_websocket_connected(&s_playback_ctx);
    if (err != ESP_OK && now_ms() - last_warning_ms >= 10000) {
      ESP_LOGW(TAG,
               "WebSocket reconnect is still pending (%s). Microphone task "
               "remains responsive.",
               esp_err_to_name(err));
      last_warning_ms = now_ms();
    }
    ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(2000));
  }
}

// ==========================================================
// REAL-TIME HEARTBEAT & SERVER PING TASK (Core 0)
// ==========================================================
// Best Practice: 15-second heartbeat cadence for hospital & clinic smart speakers.
// Continuously verifies Wi-Fi connectivity, reports RSSI, free heap, and
// ensures the speaker remains visible to the fleet server over LAN / Internet.
#define HEARTBEAT_CADENCE_MS 15000

static void heartbeat_task(void *pvParameters) {
  ESP_LOGI(TAG, "💓 [HEARTBEAT] Task initialized. Cadence: 15s (Best Practice).");
  while (1) {
    vTaskDelay(pdMS_TO_TICKS(HEARTBEAT_CADENCE_MS));

    if (captive_portal_is_active()) {
      continue;
    }

    wifi_ap_record_t ap_info = {0};
    esp_err_t wifi_err = esp_wifi_sta_get_ap_info(&ap_info);

    if (wifi_err == ESP_OK) {
      uint32_t free_heap = (uint32_t)esp_get_free_heap_size();
      bool ws_ok = ws_ready();

      ESP_LOGI(TAG, "💓 [HEARTBEAT] Wi-Fi Link: ACTIVE | SSID: '%s' | RSSI: %d dBm | Free Heap: %lu B | Server Visibility: %s",
               (char *)ap_info.ssid, ap_info.rssi, (unsigned long)free_heap,
               ws_ok ? "ONLINE (Active Audio Link)" : "STANDBY (Reachable over LAN/WAN)");

      // If persistent WebSocket is ready, dispatch periodic heartbeat telemetry frame
      if (ws_ok) {
        char hb_payload[160];
        snprintf(hb_payload, sizeof(hb_payload),
                 "{\"event\":\"heartbeat\",\"device_id\":\"%s\",\"rssi\":%d,\"heap\":%lu,\"applied_config_version\":7}",
                 s_device_id, ap_info.rssi, (unsigned long)free_heap);
        safe_ws_send_text(hb_payload, strlen(hb_payload), pdMS_TO_TICKS(100));
      }
    } else {
      ESP_LOGW(TAG, "⚠️ [HEARTBEAT] Wi-Fi Link: DISCONNECTED | Retrying AP connection...");
    }
  }
}

// Helper: pull `n_samples` of 16 kHz mono playback reference from `s_aec_ref_rb`
// (zero-padded when speaker is silent so AEC stays time-aligned).
static void aec_read_ref_samples(int16_t *dst, size_t n_samples) {
  static uint8_t s_ref_cache[2048];
  static size_t s_ref_cache_len = 0;
  if (s_aec_ref_reset) {
    s_aec_ref_reset = false;
    s_ref_cache_len = 0;
  }
  size_t need_bytes = n_samples * sizeof(int16_t);
  size_t filled = 0;

  while (filled < need_bytes) {
    if (s_ref_cache_len > 0) {
      size_t take = need_bytes - filled;
      if (take > s_ref_cache_len) take = s_ref_cache_len;
      memcpy(((uint8_t *)dst) + filled, s_ref_cache, take);
      filled += take;
      if (take < s_ref_cache_len) {
        memmove(s_ref_cache, s_ref_cache + take, s_ref_cache_len - take);
      }
      s_ref_cache_len -= take;
      continue;
    }
    if (!s_aec_ref_rb) break;
    size_t item_sz = 0;
    uint8_t *item = (uint8_t *)xRingbufferReceive(s_aec_ref_rb, &item_sz, 0);
    if (!item) break;
    size_t copy_sz = item_sz;
    if (copy_sz > sizeof(s_ref_cache)) copy_sz = sizeof(s_ref_cache);
    memcpy(s_ref_cache, item, copy_sz);
    s_ref_cache_len = copy_sz;
    vRingbufferReturnItem(s_aec_ref_rb, (void *)item);
  }
  if (filled < need_bytes) {
    memset(((uint8_t *)dst) + filled, 0, need_bytes - filled);
  }
}

// ==========================================================
// MIC STREAMING TASK (Core 1) — with esp-sr AEC + Full-Duplex ASR
// ==========================================================
static void continuous_mic_stream_task(void *pvParameters) {
  int chunk_samples = CHUNK_SAMPLES;
  int chunk_raw_bytes = chunk_samples * CHANNELS * sizeof(int32_t);
  int32_t *raw_chunk = (int32_t *)malloc(chunk_raw_bytes);
  if (!raw_chunk) {
    ESP_LOGE(TAG, "Failed to allocate raw chunk buffer!");
    vTaskDelete(NULL);
    return;
  }

  for (int f = 0; f < 5; f++) // flush stale ADC data
    esp_get_feed_data(true, (int16_t *)raw_chunk, chunk_raw_bytes);

  int16_t *chunk_mono = (int16_t *)malloc(CHUNK_SAMPLES * sizeof(int16_t));
  int16_t *preroll = (int16_t *)calloc(CHUNK_SAMPLES * 2, sizeof(int16_t));
#define PRECONN_CHUNKS 96 // ~3.0 seconds of pre-connect speech buffer during Sleep wake-up/reconnect
  int16_t (*preconn_buf)[CHUNK_SAMPLES] = (int16_t (*)[CHUNK_SAMPLES])calloc(PRECONN_CHUNKS * CHUNK_SAMPLES, sizeof(int16_t));
  int preconn_count = 0;
  if (!chunk_mono || !preroll || !preconn_buf) {
    ESP_LOGE(TAG, "Failed to allocate mic processing buffers!");
    if (raw_chunk) free(raw_chunk);
    if (chunk_mono) free(chunk_mono);
    if (preroll) free(preroll);
    if (preconn_buf) free(preconn_buf);
    vTaskDelete(NULL);
    return;
  }

  // Initialize Espressif esp-sr AFE in Full-Duplex 1-Mic mode ("MR": Mic 1 + Playback Reference)
  // Using "MR" avoids 2nd-mic channel saturation on ES7210 while keeping AEC_MODE_FD_LOW_COST.
  srmodel_list_t *sr_models = esp_srmodel_init("model");
  const esp_afe_sr_iface_t *afe_handle = NULL;
  esp_afe_sr_data_t *afe_data = NULL;
  int afe_feed_chunk = CHUNK_SAMPLES;
  int16_t *afe_in_buf = NULL;
  int16_t *afe_ref_buf = NULL;

  afe_config_t *afe_cfg = afe_config_init("MR", sr_models, AFE_TYPE_FD, AFE_MODE_LOW_COST);
  if (afe_cfg) {
    afe_cfg->aec_init = true;
    afe_cfg->aec_mode = AEC_MODE_FD_LOW_COST;
    afe_cfg->aec_filter_length = 4;
    afe_cfg->aec_nlp_level = AEC_NLP_LEVEL_AGGR;
    afe_cfg->se_init = false;
    afe_cfg->ns_init = false;
    afe_cfg->vad_init = true;
    afe_cfg->vad_mode = VAD_MODE_0;
    afe_cfg->vad_min_speech_ms = 64;
    afe_cfg->vad_min_noise_ms = 300;
    afe_cfg->vad_delay_ms = 64;
    char *wn_name = sr_models ? esp_srmodel_filter(sr_models, ESP_WN_PREFIX, NULL) : NULL;
    afe_cfg->wakenet_init = (wn_name != NULL);
    afe_cfg->wakenet_model_name = wn_name;
    afe_cfg->wakenet_mode = DET_MODE_95;
    afe_cfg->afe_linear_gain = 1.2f;
    afe_cfg->agc_init = (wn_name != NULL);
    afe_cfg->agc_mode = AFE_AGC_MODE_WAKENET;
    afe_cfg->agc_compression_gain_db = 15;
    afe_cfg->afe_perferred_core = 0;
    afe_cfg->afe_perferred_priority = 6;
    afe_cfg->memory_alloc_mode = AFE_MEMORY_ALLOC_MORE_PSRAM;
    afe_cfg = afe_config_check(afe_cfg);
    afe_config_print(afe_cfg);
    afe_handle = esp_afe_handle_from_config(afe_cfg);
    if (afe_handle) {
      afe_data = afe_handle->create_from_config(afe_cfg);
    }
    afe_config_free(afe_cfg);
  }
  if (afe_data && afe_handle) {
    if (afe_handle->set_wakenet_threshold) {
      afe_handle->set_wakenet_threshold(afe_data, 1, 0.40f);
    }
    if (afe_handle->enable_wakenet) {
      afe_handle->enable_wakenet(afe_data);
    }
    afe_feed_chunk = afe_handle->get_feed_chunksize(afe_data);
    int afe_nch = afe_handle->get_feed_channel_num(afe_data);
    afe_in_buf = (int16_t *)malloc(afe_feed_chunk * afe_nch * sizeof(int16_t));
    afe_ref_buf = (int16_t *)malloc(afe_feed_chunk * sizeof(int16_t));
    ESP_LOGI(TAG, "🎧 [AEC-FD] esp-sr AFE initialized (feed=%d, fetch=%d, ch=%d)",
             afe_feed_chunk, afe_handle->get_fetch_chunksize(afe_data), afe_nch);
  } else {
    ESP_LOGW(TAG, "⚠️ [AEC-FD] esp-sr AFE init failed; falling back to raw mono mic");
  }

  // Initialize Espressif MultiNet7 English neural keyword recognizer ("LIRA" + "HELLO ASSISTANT")
  const esp_mn_iface_t *multinet = NULL;
  model_iface_data_t *mn_data = NULL;
  int mn_chunk = CHUNK_SAMPLES;
  if (sr_models) {
    char *mn_name = esp_srmodel_filter(sr_models, ESP_MN_PREFIX, ESP_MN_ENGLISH);
    if (mn_name) {
      multinet = esp_mn_handle_from_name(mn_name);
      if (multinet) {
        mn_data = multinet->create(mn_name, 4000);
        if (mn_data) {
          mn_chunk = multinet->get_samp_chunksize(mn_data);
          esp_mn_commands_alloc(multinet, mn_data);
          esp_mn_commands_add(1, "lira");
          esp_mn_commands_add(2, "hello assistant");
          // Distractor phrases (cmd >= 10, ignored on match) give MultiNet7 competing
          // hypotheses against clinic background speech without overlapping "lira".
          static const char *const k_mn_distractors[] = {
              "patient", "doctor", "record", "blood", "listen",
              "okay", "sorry", "report", "sugar", "check",
          };
          for (size_t di = 0; di < sizeof(k_mn_distractors) / sizeof(k_mn_distractors[0]); di++) {
            esp_mn_commands_add(10 + (int)di, k_mn_distractors[di]);
          }
          esp_mn_error_t *mn_err = esp_mn_commands_update();
          if (mn_err) {
            ESP_LOGW(TAG, "⚠️ [MultiNet7] %d command phrase(s) failed to parse", mn_err->num);
          }
          multinet->set_det_threshold(mn_data, 0.35f);
          multinet->print_active_speech_commands(mn_data);
          ESP_LOGI(TAG, "🧠 [MultiNet7] Initialized '%s' (chunk=%d, thresh=0.35)", mn_name, mn_chunk);
        }
      }
    } else {
      ESP_LOGD(TAG, "MultiNet7 model not present; using WakeNet9 ('wn9_heykira_tts3')");
    }
  }

  int pre_chunks = 0; // how many of those are valid (0..2)
  int wake_hits = 0;

  int speech_accum_ms = 0;
  int silence_accum_ms = 0;
  const int chunk_duration_ms = (CHUNK_SAMPLES * 1000) / SAMPLE_RATE; // 32 ms

  s_last_speech_time_ms = now_ms();
  float hpf_x1 = 0.0f, hpf_y1 = 0.0f; // 120 Hz High-Pass Filter state (strips AC/hall hum & thumps)
  ESP_LOGI(TAG, "🎙️ Mic streaming engine started.");

  while (1) {
    if (esp_get_feed_data(true, (int16_t *)raw_chunk, chunk_raw_bytes) !=
        ESP_OK) {
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }

    int out_samples = chunk_samples;
    bool aec_vad_speech = false;
    bool afe_wakenet_hit = false;
    static int16_t s_vad_cache_buf[4096]; // up to 8192 bytes (256 ms @ 16 kHz)
    static vad_state_t s_prev_afe_vad = VAD_SILENCE;
    int vad_cache_bytes = 0;

    if (afe_data && afe_handle && afe_in_buf && afe_ref_buf) {
      // Feed Mic 1 + speaker playback reference ("MR") into esp-sr AFE
      int fed = 0;
      while (fed + afe_feed_chunk <= chunk_samples) {
        aec_read_ref_samples(afe_ref_buf, afe_feed_chunk);
        for (int i = 0; i < afe_feed_chunk; i++) {
          int idx = fed + i;
          afe_in_buf[2 * i + 0] = (int16_t)(raw_chunk[CHANNELS * idx + 0] >> 16);
          afe_in_buf[2 * i + 1] = afe_ref_buf[i];
        }
        afe_handle->feed(afe_data, afe_in_buf);
        fed += afe_feed_chunk;
      }

      afe_fetch_result_t *afe_res = NULL;
      int fetched_samples = 0;
      int16_t hpf_tmp[CHUNK_SAMPLES];
      while (fetched_samples < chunk_samples) {
        afe_fetch_result_t *f = afe_handle->fetch_with_delay(
            afe_data, fetched_samples == 0 ? pdMS_TO_TICKS(5) : 0);
        if (!f || f->ret_value == ESP_FAIL || !f->data || f->data_size <= 0) {
          break;
        }
        int fsamp = f->data_size / sizeof(int16_t);
        if (fetched_samples + fsamp > CHUNK_SAMPLES) {
          fsamp = CHUNK_SAMPLES - fetched_samples;
        }
        memcpy(hpf_tmp + fetched_samples, f->data, fsamp * sizeof(int16_t));
        fetched_samples += fsamp;
        if (f->wakeup_state == WAKENET_DETECTED) {
          afe_wakenet_hit = true;
        }
        if (f->vad_state == VAD_SPEECH) {
          aec_vad_speech = true;
          if (s_prev_afe_vad == VAD_SILENCE && f->vad_cache && f->vad_cache_size > 0 && vad_cache_bytes == 0) {
            int copy_b = f->vad_cache_size & ~3; // keep 4-byte aligned for IMA-ADPCM
            if (copy_b > (int)sizeof(s_vad_cache_buf)) {
              copy_b = (int)sizeof(s_vad_cache_buf);
            }
            if (copy_b > 0) {
              memcpy(s_vad_cache_buf, f->vad_cache, copy_b);
              vad_cache_bytes = copy_b;
            }
          }
        }
        s_prev_afe_vad = f->vad_state;
        afe_res = f;
      }
      if (!afe_res || fetched_samples <= 0) {
        continue;
      }
      out_samples = fetched_samples;

      // Apply 120 Hz High-Pass Filter on AEC-cleaned output
      for (int i = 0; i < out_samples; i++) {
        float x = (float)hpf_tmp[i];
        float y = 0.954f * (hpf_y1 + x - hpf_x1);
        hpf_x1 = x;
        hpf_y1 = y;
        if (y > 32767.0f) y = 32767.0f;
        if (y < -32768.0f) y = -32768.0f;
        chunk_mono[i] = (int16_t)y;
      }
    } else {
      // Fallback: ES7210 2ch/32-bit -> mono 16-bit + 120 Hz High-Pass Filter
      for (int i = 0; i < chunk_samples; i++) {
        int32_t ch0 = (int32_t)(raw_chunk[CHANNELS * i + 0] >> 16);
        int32_t ch1 = (int32_t)(raw_chunk[CHANNELS * i + 1] >> 16);
        float x = (float)((ch0 + ch1) / 2);
        float y = 0.954f * (hpf_y1 + x - hpf_x1);
        hpf_x1 = x;
        hpf_y1 = y;
        if (y > 32767.0f) y = 32767.0f;
        if (y < -32768.0f) y = -32768.0f;
        chunk_mono[i] = (int16_t)y;
      }
    }

    float rms = compute_pcm_rms(chunk_mono, out_samples);
    int64_t t = now_ms();

    // 0. While speaking, ONLY the "LIRA" wakeword on AEC-cleaned audio may barge in.
    //    Uses MultiNet7 neural recognizer when available (falls back to formant detector).
    static bool s_was_speaking = false;
    static int s_think_hits = 0;
    bool speaking_now = (s_conv_state == CONV_STATE_SPEAKING);
    if ((speaking_now && !s_was_speaking) || s_clean_mn_on_speaking) {
      s_clean_mn_on_speaking = false;
      if (mn_data && multinet) {
        multinet->clean(mn_data);
      }
      wakeword_reset();
    }
    s_was_speaking = speaking_now;
    if (s_conv_state != CONV_STATE_THINKING) {
      s_think_hits = 0;
    }
    // 0. While speaking, ONLY neural WakeNet ('HEY KIRA') on AEC-cleaned audio may barge in.
    //    Generic VAD / random speech / coughs / speaker echo must never interrupt.
    wakeword_set_playback_active(speaking_now);
    if (s_conv_state == CONV_STATE_SPEAKING) {
      bool wakenet_barge = !captive_portal_is_active() && afe_wakenet_hit;

      if (wakenet_barge) {
        ESP_LOGI(TAG, "🛑 [BARGE-IN] WakeNet 'HEY KIRA' confirmed while speaking (rms=%.1f)! Interrupting playback.", rms);
        request_interruption("hey kira barge-in");
        if (afe_data && afe_handle && afe_handle->enable_wakenet) {
          afe_handle->enable_wakenet(afe_data);
        }
        s_playback_ended_time_ms = 0; // allow immediate listening for the user's interrupting question
        s_pending_wake_event = false;
        speech_accum_ms = 0;
        silence_accum_ms = 0;
        pre_chunks = wake_hits = 0;
        s_conv_state = CONV_STATE_LISTENING;
        s_last_speech_time_ms = t;
        update_led_state(CONV_STATE_LISTENING);
        continue; // discard the "LIRA" trigger frame itself and wait cleanly for the doctor's question
      } else {
        speech_accum_ms = silence_accum_ms = 0;
      }
      // Keep a rolling two-frame pre-roll while assistant audio is playing.
      if (s_conv_state == CONV_STATE_SPEAKING) {
        memcpy(preroll, preroll + chunk_samples,
               chunk_samples * sizeof(int16_t));
        memcpy(preroll + chunk_samples, chunk_mono,
               chunk_samples * sizeof(int16_t));
        continue;
      }
    }
    // Briefly mute the echo tail after the speaker stops (shorter when AEC is active).
    int holdoff_ms = afe_data ? 120 : MIC_HOLDOFF_AFTER_PLAYBACK_MS;
    if ((t - s_playback_ended_time_ms) < holdoff_ms) {
      speech_accum_ms = silence_accum_ms = 0;
      pre_chunks = wake_hits = 0;
      continue;
    }

    // 1. SLEEP MODE: WebSocket is disconnected.
    // Listen EXCLUSIVELY for local wakeword ("Hello Assistant" or "LIRA").
    // Ambient room noise, coughing, or random speech will NEVER wake up the device.
    if (s_conv_state == CONV_STATE_SLEEP || s_ws_sleep) {
      if (s_button_locked_sleep || (t - s_sleep_entered_ms) < 1500) {
        if (mn_data && multinet) {
          multinet->clean(mn_data);
        }
        wakeword_reset();
        wake_hits = 0;
        continue; // Button-locked sleep ignores all mic/crowd noise until button is pressed again
      }
      if (s_sleep_countdown_active && strstr(s_sleep_countdown_reason, "goodbye") != NULL) {
        if (mn_data && multinet) {
          multinet->clean(mn_data);
        }
        wakeword_reset();
        wake_hits = 0;
        continue; // Do not let goodbye echo/ambient noise cancel an explicit goodbye sleep countdown
      }

      // Only WakeNet9 ('HEY KIRA') wakes from SLEEP
      const char *trigger_name = NULL;
      bool ww_hit = false;
      if (afe_wakenet_hit) {
        trigger_name = "HEY KIRA";
        ww_hit = true;
        if (afe_data && afe_handle && afe_handle->enable_wakenet) {
          afe_handle->enable_wakenet(afe_data);
        }
        ESP_LOGI(TAG, "🧠 [WakeNet SLEEP] Matched 'HEY KIRA' (rms=%.1f)", rms);
      }
      if (ww_hit && trigger_name) {
        wakeword_reset();
        ESP_LOGI(TAG, "🎯 Wakeword detected in SLEEP: '%s'! Waking up instantly and switching to LISTENING...",
                 trigger_name);
        s_pending_wake_event = true;
        exit_sleep_mode(trigger_name);
        speech_accum_ms = chunk_duration_ms * WAKE_CONFIRM_CHUNKS;
        silence_accum_ms = 0;
        pre_chunks = wake_hits = 0;
        preconn_count = 0;
      } else {
        wake_hits = 0;
      }
      continue;
    }

    // 2. STANDBY: wait for confirmed voice activity or wakeword
    if (s_conv_state == CONV_STATE_STANDBY) {
      // 2-minute inactivity timeout: if no conversation for 2 minutes,
      // disconnect and sleep
      if ((t - s_last_speech_time_ms) > (INACTIVITY_SLEEP_TIMEOUT_S * 1000)) {
        ESP_LOGI(TAG,
                 "⏳ No conversation for %d seconds. Starting 7->1 LED sleep countdown...",
                 INACTIVITY_SLEEP_TIMEOUT_S);
        start_sleep_countdown("2 minutes inactivity");
        continue;
      }

      if (s_sleep_countdown_active && strstr(s_sleep_countdown_reason, "goodbye") != NULL) {
        wakeword_reset();
        wake_hits = 0;
        continue; // Do not let goodbye echo/ambient noise cancel an explicit goodbye sleep countdown
      }

      // Only WakeNet9 ('HEY KIRA') activates from STANDBY
      const char *standby_kw = NULL;
      bool ww_hit = false;
      if (afe_wakenet_hit) {
        standby_kw = "HEY KIRA";
        ww_hit = true;
        if (afe_data && afe_handle && afe_handle->enable_wakenet) {
          afe_handle->enable_wakenet(afe_data);
        }
        ESP_LOGI(TAG, "🧠 [WakeNet STANDBY] Matched 'HEY KIRA' (rms=%.1f)", rms);
      }
      if (ww_hit && standby_kw) {
        wakeword_reset();
        if (captive_portal_is_active()) {
          continue; // Ignore wakewords while SoftAP Captive Portal Wi-Fi setup is running
        }
        ESP_LOGI(TAG, "🎯 Wakeword confirmed in STANDBY: '%s'. Activating session.", standby_kw);
        if (!ws_ready()) {
          // Reconnect runs in websocket_maintenance_task; never block the
          // real-time mic task while it repairs the connection.
          ESP_LOGW(TAG, "WebSocket is not connected; this utterance was not "
                        "sent. Waiting for reconnect.");
          wake_hits = 0;
          pre_chunks = 0;
          speech_accum_ms = silence_accum_ms = 0;
          continue;
        }

        cancel_sleep_countdown();
        s_conv_state = CONV_STATE_LISTENING;
        s_last_speech_time_ms = t;
        s_pending_wake_event = true;
        update_led_state(CONV_STATE_LISTENING);
        // Do not flush wake-word preroll/trigger chunk so trailing syllables of 'Hey Kira' never leak into the question.
        speech_accum_ms = 0;
        silence_accum_ms = 0;
        pre_chunks = wake_hits = 0;
      } else {
        if (rms < VAD_WAKE_THRESHOLD_RMS)
          wake_hits = 0;
        // slide pre-roll window
        memcpy(preroll, preroll + chunk_samples,
               chunk_samples * sizeof(int16_t));
        memcpy(preroll + chunk_samples, chunk_mono,
               chunk_samples * sizeof(int16_t));
        if (pre_chunks < 2)
          pre_chunks++;
      }
      continue;
    }

    // 3. LISTENING: stream to Gemini until the user stops talking
    if (s_conv_state == CONV_STATE_LISTENING) {
      bool listening_voice = aec_vad_speech || (rms >= VAD_ACTIVE_THRESHOLD_RMS);
      if (listening_voice || speech_accum_ms > 0) {
        s_last_speech_time_ms = t;
        if (listening_voice) {
          speech_accum_ms += chunk_duration_ms;
          silence_accum_ms = 0;
        } else {
          silence_accum_ms += chunk_duration_ms;
        }

        if (ws_ready() && (s_session_ready || ((t - s_ws_connected_ms) >= 1500))) {
          if (s_pending_wake_event) {
            s_pending_wake_event = false;
            if (preconn_count <= 3) {
              const char *wake_evt = "{\"event\":\"user_utterance\",\"text\":\"Hello assistant\"}";
              safe_ws_send_text(wake_evt, strlen(wake_evt), pdMS_TO_TICKS(300));
              ESP_LOGI(TAG, "📤 Dispatched wake utterance event to Gemini");
            } else {
              ESP_LOGI(TAG, "📤 Skipping canned greeting; doctor already spoke %d buffered chunks", preconn_count);
            }
          }
          if (preconn_count > 0) {
            for (int p = 0; p < preconn_count; p++) {
              send_mic_audio_chunk(preconn_buf[p],
                                   CHUNK_MONO_BYTES, pdMS_TO_TICKS(500));
            }
            ESP_LOGI(TAG, "📤 Flushed %d buffered speech chunks post-connect", preconn_count);
            preconn_count = 0;
          }
          if (speech_accum_ms == chunk_duration_ms && listening_voice && vad_cache_bytes > 0) {
            for (int off = 0; off < vad_cache_bytes; off += 2048) {
              int seg = vad_cache_bytes - off;
              if (seg > 2048) seg = 2048;
              send_mic_audio_chunk(((const uint8_t *)s_vad_cache_buf) + off, seg, pdMS_TO_TICKS(100));
            }
          }
          if (send_mic_audio_chunk(chunk_mono,
                                   CHUNK_MONO_BYTES, pdMS_TO_TICKS(500)) < 0) {
            ESP_LOGW(TAG, "Failed to stream PCM frame!");
          }
        } else {
          // Socket connecting in background on Core 0: buffer chunks so speech is not lost
          if (preconn_count < PRECONN_CHUNKS) {
            memcpy(preconn_buf[preconn_count++], chunk_mono, CHUNK_MONO_BYTES);
          }
        }

        if (silence_accum_ms >= SILENCE_TIMEOUT_MS) {
          if (speech_accum_ms >= MIN_SPEECH_DURATION_MS) {
            ESP_LOGI(TAG,
                     "⏹️ Utterance complete (speech %d ms, silence %d ms). "
                     "Waiting for Gemini...",
                     speech_accum_ms, silence_accum_ms);
            const char *eot = "{\"event\":\"audio_end\"}";
            if (ws_ready() && safe_ws_send_text(eot, strlen(eot), pdMS_TO_TICKS(500)) >= 0) {
              s_conv_state = CONV_STATE_THINKING;
              s_last_speech_time_ms = t;
              update_led_state(CONV_STATE_THINKING);
            } else {
              ESP_LOGW(TAG, "WebSocket not ready for audio_end; returning to Standby.");
              s_conv_state = CONV_STATE_STANDBY;
              s_last_speech_time_ms = t;
              update_led_state(CONV_STATE_STANDBY);
            }
            // NOTE: no ring-buffer flush here. Gemini may already be replying
            // and a flush would delete the first words of the answer.
          } else {
            ESP_LOGI(TAG, "…ignored a short noise blip (%d ms)",
                     speech_accum_ms);
          }
          speech_accum_ms = silence_accum_ms = 0;
          preconn_count = 0;
        }
      } else if ((t - s_last_speech_time_ms) >
                 (IDLE_STANDBY_TIMEOUT_S * 1000)) {
        ESP_LOGI(TAG, "⏳ Idle %d s. Back to Standby.", IDLE_STANDBY_TIMEOUT_S);
        s_conv_state = CONV_STATE_STANDBY;
        update_led_state(CONV_STATE_STANDBY);
        preconn_count = 0;
      }
      continue;
    }

    // 4. THINKING: wait for audio / turn_complete, only abort if AFE VAD confirms real speech
    if (s_conv_state == CONV_STATE_THINKING) {
      if ((afe_data ? aec_vad_speech : true) && rms >= 160.0f) {
        s_think_hits++;
      } else {
        s_think_hits = 0;
      }
      if (s_think_hits >= 4) {
        s_think_hits = 0;
        ESP_LOGI(TAG,
                 "🗣️ Doctor speaking (RMS %.1f) during thinking. Resuming "
                 "active listening.",
                 rms);
        cancel_sleep_countdown();
        s_conv_state = CONV_STATE_LISTENING;
        s_last_speech_time_ms = t;
        speech_accum_ms = chunk_duration_ms;
        silence_accum_ms = 0;
        update_led_state(CONV_STATE_LISTENING);
        if (ws_ready() && send_mic_audio_chunk(chunk_mono,
                                               CHUNK_MONO_BYTES, pdMS_TO_TICKS(1000)) < 0)
          ESP_LOGW(TAG, "Failed to stream PCM frame!");
        continue;
      }
      speech_accum_ms = silence_accum_ms = 0;
      if ((t - s_last_speech_time_ms) > GEMINI_RESPONSE_TIMEOUT_MS) {
        ESP_LOGW(TAG,
                 "⚠️ Thinking timeout after %d ms. Returning to Standby.",
                 GEMINI_RESPONSE_TIMEOUT_MS);
        s_think_hits = 0;
        cancel_sleep_countdown();
        flush_playback_ringbuffer();
        s_conv_state = CONV_STATE_STANDBY;
        s_last_speech_time_ms = t;
        update_led_state(CONV_STATE_STANDBY);
      }
      continue;
    }
  }
  free(raw_chunk);
}

// ==========================================================
// BUTTONS
// ==========================================================
#define GPIO_BTN_BOOT GPIO_NUM_0

static void toggle_conversation(const char *who) {
  if (s_conv_state == CONV_STATE_SLEEP || s_ws_sleep) {
    ESP_LOGI(TAG, "🔘 %s -> Waking up from SLEEP mode", who);
    exit_sleep_mode(who);
    return;
  }
  if (s_conv_state == CONV_STATE_STANDBY) {
    ESP_LOGI(TAG, "🔘 %s -> Conversation ACTIVATED", who);
    if (!ws_ready()) {
      ESP_LOGW(TAG, "Cannot activate conversation: WebSocket is disconnected; "
                    "reconnect is in progress.");
      s_conv_state = CONV_STATE_STANDBY;
      return;
    }
    s_last_speech_time_ms = now_ms();
    s_conv_state = CONV_STATE_LISTENING;
    update_led_state(CONV_STATE_LISTENING);
  } else {
    ESP_LOGI(TAG, "🔘 %s -> Entering SLEEP mode (Standby)", who);
    request_interruption("manual stop");
    enter_sleep_mode("manual button stop");
  }
}

static void show_volume(int vol) {
  int leds = (vol * 7 + 50) / 100;
  if (leds < 1 && vol > 0)
    leds = 1;
  s_vol_overlay_level = leds;
  s_vol_overlay_until_ms = now_ms() + 800;
}

static void gpio_button_task(void *pvParameters) {
  gpio_config_t io_conf = {
      .pin_bit_mask = (1ULL << GPIO_NUM_0), // do NOT touch GPIO 38 (WS2812)
      .mode = GPIO_MODE_INPUT,
      .pull_up_en = GPIO_PULLUP_ENABLE,
      .pull_down_en = GPIO_PULLDOWN_DISABLE,
      .intr_type = GPIO_INTR_DISABLE,
  };
  gpio_config(&io_conf);

  bool prev_boot_state = 1;
  uint32_t boot_press_start_ms = 0;
  bool boot_long_handled = false;
  bool prev_set_pressed = false;
  uint32_t set_press_start_ms = 0;
  bool set_long_handled = false;
  uint16_t prev_tca_val = 0xFFFF;

  while (1) {
    bool boot_pressed = (gpio_get_level(GPIO_BTN_BOOT) == 0);
    if (boot_pressed) {
      if (prev_boot_state == 1) {
        boot_press_start_ms = now_ms();
        boot_long_handled = false;
      } else if (!boot_long_handled && (now_ms() - boot_press_start_ms >= 3000)) {
        boot_long_handled = true;
        ESP_LOGI(TAG, "🔘 [SETUP_MODE] BOOT button held for 3s! Launching SoftAP Captive Portal: 'YHealth-Setup'...");
        rgb_led_set_all(0, 80, 200); // Blue indicator for setup mode
        esp_wifi_disconnect();
        if (s_persistent_ws_client) {
          esp_websocket_client_stop(s_persistent_ws_client);
          esp_websocket_client_destroy(s_persistent_ws_client);
          s_persistent_ws_client = NULL;
          s_ws_connected = false;
        }
        captive_portal_start(NULL);
      }
    } else {
      if (prev_boot_state == 0 && !boot_long_handled) {
        toggle_conversation("BOOT button");
      }
    }
    prev_boot_state = !boot_pressed;

    uint16_t tca_val = bsp_board_read_tca9555_inputs();
    if (tca_val != prev_tca_val && tca_val != 0xFFFF) {
      uint8_t port1 = (uint8_t)(tca_val >> 8);
      uint8_t prev_port1 = (uint8_t)(prev_tca_val >> 8);

      if ((port1 & 0x02) == 0 &&
          (prev_port1 & 0x02) != 0) { // Button 1: Vol +15
        int v = bsp_board_get_volume() + 15;
        if (v > 100)
          v = 100;
        bsp_board_set_volume(v);
        ESP_LOGI(TAG, "🔊 Volume UP: %d%%", v);
        show_volume(v);
      }
      if ((port1 & 0x08) == 0 &&
          (prev_port1 & 0x08) != 0) { // Button 4 (0x08): Vol -15
        int v = bsp_board_get_volume() - 15;
        if (v < 0)
          v = 0;
        bsp_board_set_volume(v);
        ESP_LOGI(TAG, "🔉 Volume DOWN: %d%%", v);
        show_volume(v);
      }
      if ((port1 & 0x04) == 0 && (prev_port1 & 0x04) != 0) { // Button 2 (0x04): SET pressed
        prev_set_pressed = true;
        set_press_start_ms = now_ms();
        set_long_handled = false;
      } else if ((port1 & 0x04) != 0 && (prev_port1 & 0x04) == 0) { // SET released
        if (prev_set_pressed && !set_long_handled) {
          if (s_conv_state == CONV_STATE_SLEEP || s_ws_sleep) {
            ESP_LOGI(TAG, "🔘 [SET_BUTTON] Waking up and opening WebSocket...");
            s_button_locked_sleep = false;
            exit_sleep_mode("SET button wake");
          } else {
            ESP_LOGI(TAG, "🔘 [SET_BUTTON] Locking into Conference Sleep (WebSocket closed, mic muted)...");
            request_interruption("SET button sleep");
            s_button_locked_sleep = true;
            enter_sleep_mode("SET button lock");
          }
        }
        prev_set_pressed = false;
      }

      prev_tca_val = tca_val;
    }

    // Check K3/SET 3-second hold -> launch SoftAP Captive Portal for Wi-Fi setup
    if (prev_set_pressed && !set_long_handled && (now_ms() - set_press_start_ms >= 3000)) {
      set_long_handled = true;
      ESP_LOGI(TAG, "🔘 [WIFI_PROVISION] K3/SET held 3s! Launching SoftAP Captive Portal: 'YHealth-Setup'...");
      rgb_led_set_all(0, 80, 200);
      esp_wifi_disconnect();
      if (s_persistent_ws_client) {
        esp_websocket_client_stop(s_persistent_ws_client);
        esp_websocket_client_destroy(s_persistent_ws_client);
        s_persistent_ws_client = NULL;
        s_ws_connected = false;
      }
      captive_portal_start(NULL);
    }
    vTaskDelay(pdMS_TO_TICKS(50));
  }
}

// Background task listening for USB Serial commands from Fleet Dashboard / WebSerial
static void usb_serial_listener_task(void *pvParameters) {
  char line[512];
  ESP_LOGI(TAG, "⚡ USB Serial Listener active. Listening for WebSerial commands (SET_WIFI, SET_SERVER, GET_DEVICE_INFO)...");
  while (1) {
    if (fgets(line, sizeof(line), stdin) != NULL) {
      char ssid[33] = {0};
      char pass[65] = {0};
      if (sscanf(line, "SET_WIFI:%32[^:]:%64[^\r\n]", ssid, pass) >= 1) {
        ESP_LOGI(TAG, "⚡ Received Wi-Fi credentials via USB: SSID='%s'", ssid);
        nvs_handle_t nvs_h;
        if (nvs_open("storage", NVS_READWRITE, &nvs_h) == ESP_OK) {
          nvs_set_str(nvs_h, "wifi_ssid", ssid);
          nvs_set_str(nvs_h, "wifi_pass", pass);
          nvs_commit(nvs_h);
          nvs_close(nvs_h);
          printf("\r\nOK:WIFI_SAVED:SSID=%s\r\n", ssid);
          fflush(stdout);
          vTaskDelay(pdMS_TO_TICKS(600));
          esp_restart();
        } else {
          printf("\r\nERR:NVS_OPEN_FAILED\r\n");
          fflush(stdout);
        }
      } else if (strncmp(line, "SET_SERVER:", 11) == 0) {
        // Format: SET_SERVER:<host>:<port>
        // Example: SET_SERVER:speakermonitoring.yhealth.me:443
        char host[128] = {0};
        char port[8] = "443";
        if (sscanf(line + 11, "%127[^:]:%7[^\r\n]", host, port) >= 1 && strlen(host) > 0) {
          ESP_LOGI(TAG, "⚡ Received server config via USB: Host='%s' Port='%s'", host, port);
          nvs_handle_t nvs_h;
          if (nvs_open("storage", NVS_READWRITE, &nvs_h) == ESP_OK) {
            nvs_set_str(nvs_h, "server_host", host);
            nvs_set_str(nvs_h, "server_port", port);
            nvs_commit(nvs_h);
            nvs_close(nvs_h);
            printf("\r\nOK:SERVER_SAVED:HOST=%s:PORT=%s\r\n", host, port);
            fflush(stdout);
          } else {
            printf("\r\nERR:NVS_OPEN_FAILED\r\n");
            fflush(stdout);
          }
        }
      } else if (strncmp(line, "SET_ID:", 7) == 0) {
        // Format: SET_ID:<device_id> (e.g., SET_ID:SPK-000001)
        char new_id[32] = {0};
        if (sscanf(line + 7, "%31[^\r\n]", new_id) == 1 && strlen(new_id) > 0) {
          unsigned long id_num = 0;
          if (sscanf(new_id, "SPK-%lu", &id_num) == 1 || sscanf(new_id, "spk-%lu", &id_num) == 1) {
            snprintf(new_id, sizeof(new_id), "SPK-%06lu", id_num);
          }
          nvs_handle_t nvs_h;
          if (nvs_open("storage", NVS_READWRITE, &nvs_h) == ESP_OK) {
            nvs_set_str(nvs_h, "device_id", new_id);
            nvs_commit(nvs_h);
            nvs_close(nvs_h);
            printf("\r\nOK:DEVICE_ID_SAVED:ID=%s\r\n", new_id);
            fflush(stdout);
            vTaskDelay(pdMS_TO_TICKS(300));
            esp_restart();
          } else {
            printf("\r\nERR:NVS_OPEN_FAILED\r\n");
            fflush(stdout);
          }
        }
      } else if (strncmp(line, "PROVISION:", 10) == 0) {
        // All-in-one provisioning: PROVISION:<ssid>:<pass>:<server_host>:<server_port>:<role>:<role_id>
        // Example: PROVISION:HomeWiFi:secret123:speakermonitoring.yhealth.me:443:doctor:6789ebb61a093d60fa691c39
        char p_ssid[33] = {0};
        char p_pass[65] = {0};
        char p_host[128] = {0};
        char p_port[8] = "443";
        char p_role[16] = "doctor";
        char p_role_id[64] = "default";

        char *ptr = line + 10;
        char *c1 = strchr(ptr, ':');
        if (c1 != NULL) {
          int s_len = (int)(c1 - ptr);
          if (s_len > 32) s_len = 32;
          strncpy(p_ssid, ptr, s_len);
          char *c2 = strchr(c1 + 1, ':');
          if (c2 != NULL) {
            int p_len = (int)(c2 - (c1 + 1));
            if (p_len > 64) p_len = 64;
            strncpy(p_pass, c1 + 1, p_len);
            char *c3 = strchr(c2 + 1, ':');
            if (c3 != NULL) {
              int h_len = (int)(c3 - (c2 + 1));
              if (h_len > 127) h_len = 127;
              strncpy(p_host, c2 + 1, h_len);
              
              char *c4 = strchr(c3 + 1, ':');
              if (c4 != NULL) {
                int port_len = (int)(c4 - (c3 + 1));
                if (port_len > 7) port_len = 7;
                strncpy(p_port, c3 + 1, port_len);
                
                char *c5 = strchr(c4 + 1, ':');
                if (c5 != NULL) {
                  int r_len = (int)(c5 - (c4 + 1));
                  if (r_len > 15) r_len = 15;
                  strncpy(p_role, c4 + 1, r_len);
                  sscanf(c5 + 1, "%63[^\r\n]", p_role_id);
                } else {
                  sscanf(c4 + 1, "%15[^\r\n]", p_role);
                }
              } else {
                sscanf(c3 + 1, "%7[^\r\n]", p_port);
              }
            } else {
              sscanf(c2 + 1, "%127[^\r\n]", p_host);
            }
          }
        }
        if (strlen(p_ssid) > 0 && strlen(p_host) > 0) {
          ESP_LOGI(TAG, "⚡ Full USB Provision: SSID='%s' Server='%s:%s' Role='%s' RoleID='%s'", 
                   p_ssid, p_host, p_port, p_role, p_role_id);
          nvs_handle_t nvs_h;
          if (nvs_open("storage", NVS_READWRITE, &nvs_h) == ESP_OK) {
            nvs_set_str(nvs_h, "wifi_ssid", p_ssid);
            nvs_set_str(nvs_h, "wifi_pass", p_pass);
            nvs_set_str(nvs_h, "server_host", p_host);
            nvs_set_str(nvs_h, "server_port", strlen(p_port) > 0 ? p_port : "443");
            nvs_set_str(nvs_h, "role", p_role);
            nvs_set_str(nvs_h, "role_id", p_role_id);
            nvs_commit(nvs_h);
            nvs_close(nvs_h);
            printf("\r\nOK:PROVISIONED:SSID=%s:HOST=%s:PORT=%s:ROLE=%s:ROLE_ID=%s\r\n", 
                   p_ssid, p_host, p_port, p_role, p_role_id);
            fflush(stdout);
            vTaskDelay(pdMS_TO_TICKS(600));
            esp_restart();
          } else {
            printf("\r\nERR:NVS_OPEN_FAILED\r\n");
            fflush(stdout);
          }
        }
      } else if (strstr(line, "GET_DEVICE_INFO") != NULL || strstr(line, "GET_MAC") != NULL) {
        uint8_t mac[6] = {0};
        esp_read_mac(mac, ESP_MAC_WIFI_STA);
        // Include current server config in device info
        const char *cur_host = s_has_nvs_server ? s_nvs_server_host : SERVER_IP;
        const char *cur_port = s_has_nvs_server ? s_nvs_server_port : SERVER_PORT;
        printf("DEVICE_INFO:{\"mac\":\"%02X:%02X:%02X:%02X:%02X:%02X\",\"device_id\":\"%s\",\"server_host\":\"%s\",\"server_port\":\"%s\"}\n",
               mac[0], mac[1], mac[2], mac[3], mac[4], mac[5], s_device_id, cur_host, cur_port);
        fflush(stdout);
      } else if (strstr(line, "DUMP_NVS") != NULL || strstr(line, "GET_STORAGE") != NULL) {
        // --- LIVE MEMORY & NVS STORAGE INSPECTOR ---
        printf("\r\n================ [CHIP & MEMORY STATUS] ================\r\n");
        printf("  • Internal Free Heap: %lu bytes\r\n", (unsigned long)esp_get_free_internal_heap_size());
        printf("  • PSRAM Free Memory : %lu bytes\r\n", (unsigned long)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
        printf("  • Min Ever Free Heap: %lu bytes\r\n", (unsigned long)esp_get_minimum_free_heap_size());
        printf("================ [NVS FLASH STORAGE KEYS] ==============\r\n");
        nvs_handle_t nvs_h;
        if (nvs_open("storage", NVS_READONLY, &nvs_h) == ESP_OK) {
          char val[128];
          size_t len;
          
          len = sizeof(val);
          if (nvs_get_str(nvs_h, "wifi_ssid", val, &len) == ESP_OK) printf("  [NVS] wifi_ssid   : '%s'\r\n", val);
          else printf("  [NVS] wifi_ssid   : <NOT SET>\r\n");

          len = sizeof(val);
          if (nvs_get_str(nvs_h, "wifi_pass", val, &len) == ESP_OK) printf("  [NVS] wifi_pass   : '********' (Set, len=%d)\r\n", (int)len);
          else printf("  [NVS] wifi_pass   : <NOT SET>\r\n");

          len = sizeof(val);
          if (nvs_get_str(nvs_h, "device_id", val, &len) == ESP_OK) printf("  [NVS] device_id   : '%s'\r\n", val);
          else printf("  [NVS] device_id   : <NOT SET>\r\n");

          len = sizeof(val);
          if (nvs_get_str(nvs_h, "dev_mac", val, &len) == ESP_OK) printf("  [NVS] dev_mac     : '%s'\r\n", val);
          else printf("  [NVS] dev_mac     : <NOT SET>\r\n");

          uint32_t seq = 0;
          if (nvs_get_u32(nvs_h, "dev_seq", &seq) == ESP_OK) printf("  [NVS] dev_seq     : %lu\r\n", (unsigned long)seq);

          len = sizeof(val);
          if (nvs_get_str(nvs_h, "role", val, &len) == ESP_OK) printf("  [NVS] role        : '%s'\r\n", val);
          else printf("  [NVS] role        : <NOT SET>\r\n");

          len = sizeof(val);
          if (nvs_get_str(nvs_h, "role_id", val, &len) == ESP_OK) printf("  [NVS] role_id     : '%s'\r\n", val);
          else printf("  [NVS] role_id     : <NOT SET>\r\n");

          len = sizeof(val);
          if (nvs_get_str(nvs_h, "server_host", val, &len) == ESP_OK) printf("  [NVS] server_host : '%s'\r\n", val);
          len = sizeof(val);
          if (nvs_get_str(nvs_h, "server_port", val, &len) == ESP_OK) printf("  [NVS] server_port : '%s'\r\n", val);

          nvs_close(nvs_h);
        } else {
          printf("  ❌ Could not open 'storage' NVS namespace!\r\n");
        }
        printf("========================================================\r\n\n");
        fflush(stdout);
      } else if (strstr(line, "CLEAR_WIFI") != NULL) {
        nvs_handle_t nvs_h;
        if (nvs_open("storage", NVS_READWRITE, &nvs_h) == ESP_OK) {
          nvs_erase_key(nvs_h, "wifi_ssid");
          nvs_erase_key(nvs_h, "wifi_pass");
          nvs_commit(nvs_h);
          nvs_close(nvs_h);
          printf("\r\nOK:WIFI_ERASED. Rebooting to Setup Mode...\r\n");
          fflush(stdout);
          vTaskDelay(pdMS_TO_TICKS(500));
          esp_restart();
        }
      }
    }
    vTaskDelay(pdMS_TO_TICKS(100));
  }
}

// ==========================================================
// MAIN
// Play local pleasant 2-tone chime upon local Wi-Fi connection
static void play_local_chime(void) {
  if (!s_playback_ctx.play_dev) return;
  #define CHIME_LEN 3200 // 200 ms @ 16 kHz
  int16_t *chime_buf = malloc(CHIME_LEN * sizeof(int16_t));
  if (!chime_buf) return;
  for (int i = 0; i < CHIME_LEN / 2; i++) {
    float t = (float)i / 16000.0f;
    float amp = 10000.0f * (1.0f - (float)i / (CHIME_LEN / 2));
    chime_buf[i] = (int16_t)(amp * sinf(2.0f * 3.14159f * 587.0f * t)); // D5
  }
  for (int i = CHIME_LEN / 2; i < CHIME_LEN; i++) {
    float t = (float)(i - CHIME_LEN / 2) / 16000.0f;
    float amp = 12000.0f * (1.0f - (float)(i - CHIME_LEN / 2) / (CHIME_LEN / 2));
    chime_buf[i] = (int16_t)(amp * sinf(2.0f * 3.14159f * 880.0f * t)); // A5
  }
  esp_codec_dev_write(s_playback_ctx.play_dev, chime_buf, CHIME_LEN * sizeof(int16_t));
  free(chime_buf);
}

// ==========================================================
// -----------------------------------------------------------------------------
// Firmware Entry Point: app_main()
// Boot sequence:
//   1. Init audio board (I2C, speaker amp, ES7210 mics, ES8311 DAC) & wakeword
//   2. Init NVS flash & RGB LEDs, then resolve permanent SPK-XXXXXX device ID
//   3. Create WebSocket mutexes & 64 KB audio playback ring buffer
//   4. Start playback, button, and USB serial tasks
//   5. Connect to Wi-Fi (or launch Captive Portal if unreachable) & sync clock
//   6. Load server/role overrides from NVS, open WebSocket, and start mic/LED/
//      heartbeat/reconnect tasks
// -----------------------------------------------------------------------------
void app_main(void) {
  ESP_LOGI(TAG, "================================================");
  ESP_LOGI(TAG, " ESP32-S3 Continuous Full-Duplex Voice Assistant");
  ESP_LOGI(TAG, "================================================");
  ESP_LOGI(TAG,
           "   • Say 'Hello Assistant' — it greets you and asks which patient");
  ESP_LOGI(TAG, "   • BOOT / Button 3: manual start-stop, Buttons 1&2: volume");

  ESP_ERROR_CHECK(esp_board_init(SAMPLE_RATE, 1, 16));
  wakeword_init();

  esp_err_t nvs_ret = nvs_flash_init();
  if (nvs_ret == ESP_ERR_NVS_NO_FREE_PAGES ||
      nvs_ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
    ESP_ERROR_CHECK(nvs_flash_erase());
    nvs_ret = nvs_flash_init();
  }
  ESP_ERROR_CHECK(nvs_ret);

  rgb_led_init();
  rgb_led_set_all_hex(LED_COLOR_BOOTING);
  vTaskDelay(pdMS_TO_TICKS(300));

  s_playback_ctx.play_dev = esp_ret_play_dev();
  s_playback_ctx.total_audio_read = 0;
  s_playback_ctx.is_playing = false;

  uint8_t mac[6] = {0};
  if (esp_read_mac(mac, ESP_MAC_WIFI_STA) == ESP_OK) {
    snprintf(s_mac_str, sizeof(s_mac_str), "%02X:%02X:%02X:%02X:%02X:%02X",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  }
  ESP_LOGI(TAG, "Hardware STA MAC: %s", s_mac_str);

  // --- Dynamic Device ID Resolution (NVS -> Silicon MAC Hash Fallback) ---
  bool is_new_device = false;
  char saved_dev_id[32] = {0};
  size_t dev_id_len = sizeof(saved_dev_id);
  nvs_handle_t nvs_ident_h;
  if (nvs_open("storage", NVS_READWRITE, &nvs_ident_h) == ESP_OK) {
    // 1. Check if an explicit device ID was already provisioned into NVS
    if (nvs_get_str(nvs_ident_h, "device_id", saved_dev_id, &dev_id_len) == ESP_OK && strlen(saved_dev_id) > 0) {
      unsigned long id_num = 0;
      if (sscanf(saved_dev_id, "SPK-%lu", &id_num) == 1 || sscanf(saved_dev_id, "spk-%lu", &id_num) == 1) {
        snprintf(s_device_id, sizeof(s_device_id), "SPK-%06lu", id_num);
      } else {
        strncpy(s_device_id, saved_dev_id, sizeof(s_device_id) - 1);
      }
    } else {
      // 2. Hardware MAC Fallback (Known Factory Units or Universal Hash)
      if (strcasecmp(s_mac_str, "28:84:85:B2:AB:8C") == 0) {
        strncpy(s_device_id, "SPK-000002", sizeof(s_device_id) - 1);
      } else if (strcasecmp(s_mac_str, "28:84:85:B2:BB:C8") == 0) {
        strncpy(s_device_id, "SPK-000001", sizeof(s_device_id) - 1);
      } else {
        // Universal silicon MAC hash for any new device
        uint32_t mac_tail = ((uint32_t)mac[3] << 16) | ((uint32_t)mac[4] << 8) | mac[5];
        snprintf(s_device_id, sizeof(s_device_id), "SPK-%06lu", (unsigned long)(mac_tail % 1000000));
      }
      is_new_device = true;
    }
    // Synchronize canonical ID into NVS
    nvs_set_str(nvs_ident_h, "device_id", s_device_id);
    nvs_set_str(nvs_ident_h, "dev_mac", s_mac_str);
    nvs_commit(nvs_ident_h);
    nvs_close(nvs_ident_h);
  }
  ESP_LOGI(TAG, "🔒 [IDENTITY_LOCK] Hardware MAC=%s permanently bound to Device ID: '%s'",
           s_mac_str, s_device_id);

  // Pre-seed Captive Portal with device identity for web display
  captive_portal_set_identity(s_device_id, s_mac_str, is_new_device);

  s_ws_connect_mutex = xSemaphoreCreateMutex();
  s_ws_send_mutex = xSemaphoreCreateMutex();
  if (!s_ws_connect_mutex || !s_ws_send_mutex) {
    ESP_LOGE(TAG, "Failed to create WebSocket mutexes!");
    rgb_led_set_all_hex(LED_COLOR_ERROR);
    return;
  }

  s_audio_play_rb = xRingbufferCreate(PLAYBACK_RB_SIZE, RINGBUF_TYPE_BYTEBUF);
  s_aec_ref_rb = xRingbufferCreate(16384, RINGBUF_TYPE_BYTEBUF);
  if (!s_audio_play_rb || !s_aec_ref_rb) {
    ESP_LOGE(TAG, "Failed to create audio ring buffers!");
    rgb_led_set_all_hex(LED_COLOR_ERROR);
    return;
  }
  xTaskCreatePinnedToCore(audio_playback_task, "audio_play_task", 6144, NULL,
                          10, NULL, 1);
  xTaskCreatePinnedToCore(gpio_button_task, "gpio_button_task", 6144, NULL, 4,
                          NULL, 0);
  // USB serial listener task with safe 5120-byte stack for WebSerial Wi-Fi provisioning & identity detection
  xTaskCreatePinnedToCore(usb_serial_listener_task, "usb_serial_task", 5120, NULL, 2, NULL, 0);

  ESP_LOGI(TAG, "Connecting to Wi-Fi...");
  if (wifi_init_sta() != ESP_OK) {
    ESP_LOGE(TAG, "Wi-Fi connection failed! Check SSID & password.");
    rgb_led_set_all_hex(LED_COLOR_ERROR);
    return;
  }

  // 🟢 Visual indication: Blink green 3 times to confirm connection
  for (int b = 0; b < 3; b++) {
    rgb_led_set_all(0, 255, 0);
    vTaskDelay(pdMS_TO_TICKS(120));
    rgb_led_set_all(0, 0, 0);
    vTaskDelay(pdMS_TO_TICKS(120));
  }
  rgb_led_set_all_hex(LED_COLOR_WIFI_OK);

  // 🔔 Local Audio chime: play pleasant ascending confirmation chime through hardware speaker
  play_local_chime();
  vTaskDelay(pdMS_TO_TICKS(300));

  // --- Ensure system time is synchronized via SNTP before validating TLS certificates ---
  ESP_LOGI(TAG, "Waiting for SNTP time synchronization for TLS certificate validation...");
  time_t now = 0;
  struct tm timeinfo = {0};
  for (int i = 0; i < 40; i++) {
    time(&now);
    localtime_r(&now, &timeinfo);
    if (timeinfo.tm_year >= (2024 - 1900)) {
      char strftime_buf[64];
      strftime(strftime_buf, sizeof(strftime_buf), "%c", &timeinfo);
      ESP_LOGI(TAG, "⏰ SNTP time synchronized: %s", strftime_buf);
      break;
    }
    vTaskDelay(pdMS_TO_TICKS(100));
  }

  // --- Load USB-provisioned server config from NVS (overrides Kconfig defaults) ---
  {
    nvs_handle_t nvs_h;
    if (nvs_open("storage", NVS_READONLY, &nvs_h) == ESP_OK) {
      size_t host_len = sizeof(s_nvs_server_host);
      size_t port_len = sizeof(s_nvs_server_port);
      if (nvs_get_str(nvs_h, "server_host", s_nvs_server_host, &host_len) == ESP_OK &&
          strlen(s_nvs_server_host) > 0) {
        // Automatically sanitize legacy dashboard URL to official voice gateway URL
        if (strcmp(s_nvs_server_host, "speakermonitoring.yhealth.me") == 0) {
          ESP_LOGW(TAG, "⚠️ Migrating legacy dashboard URL '%s' -> 'speaker.yhealth.me'", s_nvs_server_host);
          strncpy(s_nvs_server_host, "speaker.yhealth.me", sizeof(s_nvs_server_host) - 1);
        }
        s_has_nvs_server = true;
        if (nvs_get_str(nvs_h, "server_port", s_nvs_server_port, &port_len) != ESP_OK ||
            strncmp(s_nvs_server_host, "speaker.yhealth.me", 18) == 0) {
          strncpy(s_nvs_server_port, "443", sizeof(s_nvs_server_port));
        }
        s_nvs_server_tls = (strcmp(s_nvs_server_port, "443") == 0);
        ESP_LOGI(TAG, "📡 Loaded server config from NVS (USB Provisioned): Host='%s' Port='%s' TLS=%s",
                 s_nvs_server_host, s_nvs_server_port, s_nvs_server_tls ? "YES" : "NO");
      }

      // Load Role & Role ID from NVS
      size_t role_len = sizeof(s_nvs_role);
      size_t id_len = sizeof(s_nvs_role_id);
      if (nvs_get_str(nvs_h, "role", s_nvs_role, &role_len) == ESP_OK && strlen(s_nvs_role) > 0) {
        s_has_nvs_role = true;
        nvs_get_str(nvs_h, "role_id", s_nvs_role_id, &id_len);
        ESP_LOGI(TAG, "🏷️ Loaded Identity from NVS: Role='%s' | RoleID='%s'", s_nvs_role, s_nvs_role_id);
      }
      nvs_close(nvs_h);
    }
  }

  ESP_LOGI(TAG, "Opening persistent WebSocket at boot...");
  ensure_websocket_connected(&s_playback_ctx);
  if (ws_ready())
    rgb_led_set_all_hex(LED_COLOR_RELAY_CONNECTED);
  else
    rgb_led_set_all_hex(LED_COLOR_RELAY_UNAVAILABLE);
  vTaskDelay(pdMS_TO_TICKS(400));

  xTaskCreatePinnedToCore(led_animation_task, "led_anim_task", 4096, NULL, 3,
                          NULL, 0);
  s_boot_anim_done = true;
  update_led_state(s_conv_state);

  xTaskCreatePinnedToCore(websocket_maintenance_task, "ws_maintenance_task",
                          4096, NULL, 4, &s_ws_maintenance_task_handle, 0);

  xTaskCreatePinnedToCore(heartbeat_task, "heartbeat_task", 4096, NULL, 3,
                          NULL, 0);

  xTaskCreatePinnedToCore(continuous_mic_stream_task, "mic_stream_task", 16384,
                          NULL, 9, NULL, 1);

  ESP_LOGI(TAG, "✅ Free heap after all tasks: %lu bytes",
           (unsigned long)esp_get_free_heap_size());
  ESP_LOGI(TAG, "System ready.");
}
