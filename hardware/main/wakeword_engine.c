// ============================================================================
// wakeword_engine.c — Lightweight Local Acoustic Wake Word Detector
// ============================================================================
// Instead of running a heavy neural network, this file listens for the sound
// signature (vowel formants + /s/ hiss) of two wake phrases:
//   1. "LIRA"            : High vowel ("LEE" ~2600 Hz) -> Low vowel ("RAH" ~700
//   Hz)
//   2. "HELLO ASSISTANT" : Low/Mid vowel ("HELLO")    -> Sharp /s/ hiss (~5500
//   Hz)
// It adapts to room background noise automatically so fan noise won't trigger
// it.
// ============================================================================

#include "wakeword_engine.h"
#include "esp_log.h"
#include "esp_timer.h"
#include <math.h>
#include <stdlib.h>
#include <string.h>

static const char *TAG = "WAKEWORD_LOCAL";

#define SAMPLE_RATE 16000.0f // 16,000 audio samples per second

// -----------------------------------------------------------------
// Biquad Bandpass Filter (Direct Form II Transposed)
// Think of a bandpass filter as a musical sieve: it lets ONLY one
// frequency band (e.g., 700 Hz or 5500 Hz) pass through and blocks the rest.
// -----------------------------------------------------------------
typedef struct {
  float b0, b1,
      b2;       // Feed-forward math weights (computed from center frequency)
  float a1, a2; // Feedback math weights
  float d1, d2; // Filter memory from the previous 2 samples
} biquad_t;

// Calculate filter math coefficients for center frequency `f0`, sharpness `Q`,
// sample rate `fs`
static void biquad_init_bandpass(biquad_t *f, float f0, float Q, float fs) {
  float omega = 2.0f * (float)M_PI * f0 / fs; // Convert Hz to radians/sample
  float alpha = sinf(omega) / (2.0f * Q);     // Bandwidth factor
  float a0 = 1.0f + alpha;

  f->b0 = alpha / a0;
  f->b1 = 0.0f;
  f->b2 = -alpha / a0;
  f->a1 = (-2.0f * cosf(omega)) / a0;
  f->a2 = (1.0f - alpha) / a0;
  f->d1 = 0.0f;
  f->d2 = 0.0f;
}

// Feed 1 audio sample through the filter and return the filtered sample
static inline float biquad_process(biquad_t *f, float in) {
  float out = f->b0 * in + f->d1;
  f->d1 = f->b1 * in - f->a1 * out + f->d2;
  f->d2 = f->b2 * in - f->a2 * out;
  return out;
}

// Clear filter memory (used when resetting between wake word detections)
static inline void biquad_reset(biquad_t *f) {
  f->d1 = 0.0f;
  f->d2 = 0.0f;
}

// Four frequency bands we watch: Low (700Hz), Mid (1400Hz), High (2600Hz),
// Sibilant (5500Hz)
static biquad_t s_bp_low;
static biquad_t s_bp_mid;
static biquad_t s_bp_high;
static biquad_t s_bp_sib;

// DC blocker memory (removes any constant electrical offset from the
// microphone)
static float s_dc_x1 = 0.0f;
static float s_dc_y1 = 0.0f;

// -----------------------------------------------------------------
// Noise Floor Estimator (sliding minimum over ~1 second)
// Remembers the quietest moment in the last 32 audio frames (~1 second).
// That quietest level = "room background noise" (fan, AC, hum).
// Anything louder than that is actual speech!
// -----------------------------------------------------------------
#define NF_FRAMES 32 // ~1 second @ 32ms frames
typedef struct {
  float history[NF_FRAMES]; // Circular buffer of recent frame energies
  size_t head;              // Write cursor in circular buffer
  float current_floor;      // Lowest energy seen recently = noise floor
  bool primed;              // True once we have filled all 32 slots
} noise_floor_t;

static noise_floor_t s_nf_low = {0};
static noise_floor_t s_nf_mid = {0};
static noise_floor_t s_nf_high = {0};
static noise_floor_t s_nf_sib = {0};

// Record the newest frame's energy and update the minimum (noise floor)
static void noise_floor_update(noise_floor_t *nf, float energy) {
  nf->history[nf->head] = energy;
  nf->head = (nf->head + 1) % NF_FRAMES; // Wrap around at 32
  float min_val = nf->history[0];
  size_t lim = nf->primed ? NF_FRAMES : (nf->head ? nf->head : 1);
  for (size_t i = 1; i < lim; i++) {
    if (nf->history[i] < min_val)
      min_val = nf->history[i];
  }
  nf->current_floor = min_val;
  if (nf->head == 0)
    nf->primed = true;
}

// Subtract background noise: return 0 if signal is barely above the noise floor
static inline float noise_floor_gate(noise_floor_t *nf, float energy) {
  if (!nf->primed && nf->head < 4)
    return energy; // Still warming up on first 4 frames
  float thresh =
      nf->current_floor * 1.15f; // Must be at least 15% above background
  if (energy < thresh)
    return 0.0f;
  return energy - nf->current_floor;
}

// -----------------------------------------------------------------
// Syllable State Machine (remembers if syllable 1 happened recently)
// -----------------------------------------------------------------
// LIRA: "LEE" (high formant ~2600Hz) -> "RAH" (low formant ~700Hz)
typedef struct {
  bool s1_confirmed;  // True if we heard "LEE"
  int64_t last_s1_ms; // When we heard "LEE"
} lira_detector_t;

// HELLO ASSISTANT: "HELLO" (mid/low formant) -> "ASSISTANT" (sibilant /s/ burst
// 5500Hz / high ZCR)
typedef struct {
  bool hello_confirmed;  // True if we heard "HELLO"
  int64_t last_hello_ms; // When we heard "HELLO"
} hello_assistant_detector_t;

static lira_detector_t s_lira = {0};
static hello_assistant_detector_t s_ha = {0};
static bool s_playback_active = false; // true while speaker DAC is playing (freezes noise floor)

void wakeword_set_playback_active(bool active) {
  s_playback_active = active;
}

static inline int64_t get_time_ms(void) { return esp_timer_get_time() / 1000; }

// Initialize all 4 bandpass filters and clear state
void wakeword_init(void) {
  biquad_init_bandpass(&s_bp_low, 700.0f, 1.1f, SAMPLE_RATE);
  biquad_init_bandpass(&s_bp_mid, 1400.0f, 1.1f, SAMPLE_RATE);
  biquad_init_bandpass(&s_bp_high, 2600.0f, 1.1f, SAMPLE_RATE);
  biquad_init_bandpass(&s_bp_sib, 5500.0f, 1.0f, SAMPLE_RATE);
  wakeword_reset();
  ESP_LOGI(TAG, "Local acoustic wakeword engine initialized (targets: 'hello "
                "assistant', 'LIRA')");
}

// Reset filters and partial wake word syllable matches
void wakeword_reset(void) {
  biquad_reset(&s_bp_low);
  biquad_reset(&s_bp_mid);
  biquad_reset(&s_bp_high);
  biquad_reset(&s_bp_sib);
  s_dc_x1 = 0.0f;
  s_dc_y1 = 0.0f;
  memset(&s_lira, 0, sizeof(s_lira));
  memset(&s_ha, 0, sizeof(s_ha));
}

// Main entry point called every 32 ms with 512 mic samples
bool wakeword_feed_samples(const int16_t *samples, size_t count,
                           wakeword_result_t *out_result) {
  if (!samples || count == 0 || !out_result)
    return false;
  out_result->detected = false;
  out_result->confidence = 0.0f;
  out_result->keyword = "";

  int64_t now = get_time_ms();

  // 1. Measure overall loudness (RMS), peak spike, and Zero-Crossing Rate
  // (ZCR). ZCR counts how often the wave crosses 0: vowels have LOW ZCR;
  // "s/sh/f" hisses have HIGH ZCR.
  double sum_sq = 0.0;
  float max_peak = 0.0f;
  size_t zcr = 0;

  for (size_t i = 0; i < count; i++) {
    float x = (float)samples[i];
    // 1st order DC blocker (R = 0.995) strips constant 0 Hz offset
    float y = x - s_dc_x1 + 0.995f * s_dc_y1;
    s_dc_x1 = x;
    s_dc_y1 = y;

    float val = fabsf(y);
    if (val > max_peak)
      max_peak = val;
    sum_sq += (double)y * (double)y;

    if (i > 0) {
      if ((samples[i] >= 0 && samples[i - 1] < 0) ||
          (samples[i] < 0 && samples[i - 1] >= 0)) {
        zcr++; // Sample flipped sign (+ to - or - to +)
      }
    }
  }
  float raw_rms =
      sqrtf((float)(sum_sq / count)); // Average volume of this 32 ms chunk

  // Fast reject on room silence (ambient quiet is < 18); expire old syllable-1
  // matches
  if (raw_rms < 18.0f) {
    if (s_lira.s1_confirmed && (now - s_lira.last_s1_ms > 900))
      s_lira.s1_confirmed = false;
    if (s_ha.hello_confirmed && (now - s_ha.last_hello_ms > 1200))
      s_ha.hello_confirmed = false;
    return false;
  }

  // 2. Transient / cough / pop rejection: sharp clicks, taps, and loud coughs have extreme peak-to-RMS
  // ratio (crest factor). During playback, also reject extreme echo/pop bursts (> 500 RMS) so they
  // cannot self-interrupt.
  float crest_factor = (raw_rms > 10.0f) ? (max_peak / raw_rms) : 0.0f;
  if ((crest_factor > 4.2f && raw_rms > 60.0f) ||
      (s_playback_active && (raw_rms > 500.0f || crest_factor > 3.8f))) {
    wakeword_reset(); // Reset so a desk tap, cough, or echo burst doesn't count as a syllable
    return false;
  }

  // 3. Split audio into our 4 frequency bands and measure each band's RMS
  // energy
  float energy_low = 0.0f;
  float energy_mid = 0.0f;
  float energy_high = 0.0f;
  float energy_sib = 0.0f;

  for (size_t i = 0; i < count; i++) {
    float s = (float)samples[i];
    float l = biquad_process(&s_bp_low, s);
    float m = biquad_process(&s_bp_mid, s);
    float h = biquad_process(&s_bp_high, s);
    float sb = biquad_process(&s_bp_sib, s);
    energy_low += l * l;
    energy_mid += m * m;
    energy_high += h * h;
    energy_sib += sb * sb;
  }
  energy_low = sqrtf(energy_low / count);
  energy_mid = sqrtf(energy_mid / count);
  energy_high = sqrtf(energy_high / count);
  energy_sib = sqrtf(energy_sib / count);

  // 4. Update noise floor per band and compute how much speech stands out
  // (det_* & snr_*). Freeze noise floor while speaker is playing so TTS output
  // does not inflate the room baseline and mask "LIRA".
  if (!s_playback_active) {
    noise_floor_update(&s_nf_low, energy_low);
    noise_floor_update(&s_nf_mid, energy_mid);
    noise_floor_update(&s_nf_high, energy_high);
    noise_floor_update(&s_nf_sib, energy_sib);
  }

  float det_low = noise_floor_gate(&s_nf_low, energy_low);
  float det_mid = noise_floor_gate(&s_nf_mid, energy_mid);
  float det_high = noise_floor_gate(&s_nf_high, energy_high);
  float det_sib = noise_floor_gate(&s_nf_sib, energy_sib);

  // Signal-to-Noise Ratio: how many times louder this frame is than background
  // noise
  float snr_low = energy_low / (s_nf_low.current_floor + 1.0f);
  float snr_high = energy_high / (s_nf_high.current_floor + 1.0f);
  float snr_mid = energy_mid / (s_nf_mid.current_floor + 1.0f);
  float snr_sib = energy_sib / (s_nf_sib.current_floor + 1.0f);

  // -------------------------------------------------------------
  // DETECTOR A: "LIRA" ("LEE" -> "RAH") — Strict Anti-False-Trigger Formant Pair
  // -------------------------------------------------------------
  // Stage 1: "LEE" (/liː/) -> 2600Hz SNR dominates 700Hz SNR with voiced ZCR
  if ((det_high >= 10.0f && snr_high >= 3.2f) &&
      snr_high > 1.18f * snr_low && raw_rms >= 24.0f && zcr < 150) {
    s_lira.s1_confirmed = true;
    s_lira.last_s1_ms = now;
  }

  // Stage 2: "RAH" (/rɑː/) -> 700Hz SNR dominates 2600Hz SNR 128..650 ms after "LEE"
  if (s_lira.s1_confirmed) {
    int64_t delta = now - s_lira.last_s1_ms;
    if (delta >= 128 && delta <= 650) {
      if ((det_low >= 10.0f && snr_low >= 2.2f) &&
          snr_low > 1.18f * snr_high && raw_rms >= 24.0f && zcr < 90) {
        out_result->detected = true;
        out_result->confidence = 0.96f;
        out_result->keyword = "LIRA";
        memset(&s_lira, 0, sizeof(s_lira));
        ESP_LOGI(
            TAG,
            "🎯 Wakeword confirmed: 'LIRA' (delta=%lld ms, rms=%.1f, zcr=%u)",
            delta, raw_rms, (unsigned)zcr);
        return true;
      }
    } else if (delta > 650) {
      s_lira.s1_confirmed = false; // Too much time passed; forget Stage 1
    }
  }

  // -------------------------------------------------------------
  // DETECTOR B: "HELLO ASSISTANT" ("HELLO" -> "ASSISTANT")
  // -------------------------------------------------------------
  // Skip while speaker is playing: only "LIRA" is allowed to barge in, and
  // running Detector B during playback would call reset and wipe s_lira.
  if (!s_playback_active) {
    // Stage 1: "HELLO" -> Mid/low vowel formant concentration (voiced, low ZCR)
    if (((det_mid + det_low) >= 12.0f && (snr_mid + snr_low) >= 2.2f) &&
        (energy_mid + energy_low) > 1.10f * energy_sib && raw_rms >= 22.0f &&
        zcr < 95) {
      s_ha.hello_confirmed = true;
      s_ha.last_hello_ms = now;
    }

    // Stage 2: "ASSISTANT" -> Sibilant /s/ fricative burst (5500Hz spike + ZCR >= 75)
    // 160..1200 ms later (blocks single-word triggers & coughs, catches real "Hello Assistant")
    if (s_ha.hello_confirmed) {
      int64_t delta_ha = now - s_ha.last_hello_ms;
      if (delta_ha >= 160 && delta_ha <= 1200) {
        bool sibilant_burst =
            (det_sib >= 8.0f && snr_sib >= 2.0f &&
             energy_sib > 0.55f * energy_low && zcr >= 75 && raw_rms >= 22.0f);
        if (sibilant_burst) {
          out_result->detected = true;
          out_result->confidence = 0.96f;
          out_result->keyword = "HELLO ASSISTANT";
          memset(&s_ha, 0, sizeof(s_ha));
          ESP_LOGI(TAG,
                   "🎯 Wakeword confirmed: 'HELLO ASSISTANT' (delta=%lld ms, "
                   "rms=%.1f, zcr=%u)",
                   delta_ha, raw_rms, (unsigned)zcr);
          return true;
        }
      } else if (delta_ha > 1200) {
        s_ha.hello_confirmed = false; // Timed out waiting for "ASSISTANT"
      }
    }
  }

  static int64_t s_last_dbg_ms = 0;
  if (!s_playback_active && raw_rms >= 24.0f && (now - s_last_dbg_ms) >= 1000) {
    s_last_dbg_ms = now;
    ESP_LOGD(TAG,
             "WW_DBG rms=%.1f cf=%.2f zcr=%u d_ml=%.1f snr_ml=%.2f d_sib=%.1f snr_s=%.2f e_sib=%.1f e_low=%.1f ha_s1=%d",
             raw_rms, crest_factor, (unsigned)zcr, det_mid + det_low,
             snr_mid + snr_low, det_sib, snr_sib, energy_sib, energy_low,
             s_ha.hello_confirmed ? 1 : 0);
  } else if (s_playback_active && raw_rms >= 20.0f && (now - s_last_dbg_ms) >= 500) {
    s_last_dbg_ms = now;
    ESP_LOGD(TAG,
             "LIRA_DBG rms=%.1f zcr=%u d_hi=%.1f snr_hi=%.2f e_hi=%.1f d_lo=%.1f snr_lo=%.2f e_lo=%.1f lira_s1=%d",
             raw_rms, (unsigned)zcr, det_high, snr_high, energy_high,
             det_low, snr_low, energy_low, s_lira.s1_confirmed ? 1 : 0);
  }

  return false;
}
