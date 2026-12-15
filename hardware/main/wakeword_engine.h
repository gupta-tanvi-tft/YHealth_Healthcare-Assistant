#ifndef WAKEWORD_ENGINE_H
#define WAKEWORD_ENGINE_H

// ============================================================================
// wakeword_engine.h — Public Interface for On-Device Wake Word Detection
// ============================================================================
// Lets main.c feed 16 kHz mic audio chunks into the local detector to listen
// for "HELLO ASSISTANT" or "LIRA" without needing cloud internet first.
// ============================================================================

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

// Result returned whenever wakeword_feed_samples() is called
typedef struct {
    bool detected;         // true if a wake word was just recognized
    float confidence;      // confidence score (e.g. 0.96)
    const char *keyword;   // matched phrase: "LIRA" or "HELLO ASSISTANT"
} wakeword_result_t;

/**
 * Initialize the on-device wakeword detection engine (sets up frequency filters).
 */
void wakeword_init(void);

/**
 * Feed a chunk of 16kHz 16-bit mono PCM samples into the on-device engine.
 * Evaluates local acoustics for "Hello Assistant" and "LIRA".
 * 
 * @param samples Pointer to PCM sample array
 * @param count Number of samples (e.g. 512 for a 32ms chunk)
 * @param out_result Output struct populated with detection status & keyword
 * @return true if wake word was detected, false otherwise
 */
bool wakeword_feed_samples(const int16_t *samples, size_t count, wakeword_result_t *out_result);

/**
 * Reset internal state of the wakeword engine (clears filter memory & partial matches).
 */
void wakeword_reset(void);

/**
 * Tell the wakeword engine whether the speaker is currently playing audio,
 * so the room noise floor is not inflated by the speaker's own voice.
 */
void wakeword_set_playback_active(bool active);

#ifdef __cplusplus
}
#endif

#endif // WAKEWORD_ENGINE_H
