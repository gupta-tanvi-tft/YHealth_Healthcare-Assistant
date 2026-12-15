#ifndef IMA_ADPCM_H
#define IMA_ADPCM_H

#include <stddef.h>
#include <stdint.h>

// ==============================================================================
// IMA-ADPCM AUDIO CODEC (4x Compression: 16-bit PCM -> 4-bit ADPCM nibbles)
// ==============================================================================
// Instead of sending every 16-bit audio sample raw (2 bytes), IMA-ADPCM predicts
// the next sample and sends only the difference using 4 bits (half a byte).
// Every WebSocket packet starts with a 4-byte sync header [valprev_lo, valprev_hi,
// index, 0] so each packet can be decoded cleanly even if another packet drops.
// ==============================================================================

// Tracks the running encoder state across audio chunks.
typedef struct {
  int16_t valprev; // Last predicted 16-bit audio sample (-32768 to 32767)
  uint8_t index;   // Current position (0..88) inside k_adpcm_step_table
} adpcm_state_t;

// Step-index adjustment table: shifts the quantizer step size up on big jumps
// (2, 4, 6, 8) or down on quiet/smooth speech (-1) based on the 4-bit code.
static const int8_t k_adpcm_index_table[16] = {
    -1, -1, -1, -1, 2, 4, 6, 8,
    -1, -1, -1, -1, 2, 4, 6, 8,
};

// Standard 89-level IMA quantizer step sizes (exponentially spaced from 7 to 32767).
static const int16_t k_adpcm_step_table[89] = {
    7,     8,     9,     10,    11,    12,    13,    14,    16,    17,
    19,    21,    23,    25,    28,    31,    34,    37,    41,    45,
    50,    55,    60,    66,    73,    80,    88,    97,    107,   118,
    130,   143,   157,   173,   190,   209,   230,   253,   279,   307,
    337,   371,   408,   449,   494,   544,   598,   658,   724,   796,
    876,   963,   1060,  1166,  1282,  1411,  1552,  1707,  1878,  2066,
    2272,  2499,  2749,  3024,  3327,  3660,  4026,  4428,  4871,  5358,
    5894,  6484,  7132,  7845,  8630,  9493,  10442, 11487, 12635, 13899,
    15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
};

/*
 * Encodes `n_samples` (must be even) of 16-bit PCM into an ADPCM packet:
 *   Bytes 0..3 : 4-byte state header (<hBB: int16 valprev, uint8 index, 0)
 *   Bytes 4..  : 4-bit nibbles, high nibble first (matches Python `audioop.lin2adpcm`)
 * Returns total encoded packet length in bytes (4 + n_samples / 2).
 */
static inline size_t adpcm_encode_packet(const int16_t *pcm, size_t n_samples,
                                         uint8_t *out, adpcm_state_t *st) {
  int valpred = st->valprev; // Start from previous chunk's last predicted sample
  int index = st->index;     // Start from previous chunk's step index
  if (index < 0) index = 0;  // Clamp index to valid table bounds [0, 88]
  if (index > 88) index = 88;

  // Write the 4-byte header BEFORE encoding so the decoder starts from the exact same state
  out[0] = (uint8_t)(valpred & 0xFF);        // valprev low byte (little-endian)
  out[1] = (uint8_t)((valpred >> 8) & 0xFF); // valprev high byte
  out[2] = (uint8_t)index;                   // step table index
  out[3] = 0;                                // reserved padding byte

  int step = k_adpcm_step_table[index]; // Current quantizer step size
  size_t out_pos = 4;                   // Write compressed bytes starting after 4-byte header
  uint8_t out_byte = 0;                 // Holds two 4-bit nibbles before writing 1 byte
  int bufferstep = 1;                   // 1 = pack high nibble first, 0 = pack low nibble & flush

  for (size_t i = 0; i < n_samples; i++) {
    int diff = (int)pcm[i] - valpred; // Error between actual sample and our prediction
    int sign = (diff < 0) ? 8 : 0;    // Bit 3 of 4-bit code stores sign (1 = negative)
    if (sign) diff = -diff;           // Quantize magnitude only

    // Quantize |diff| into a 3-bit code (0..7) and accumulate reconstructed delta (vpdiff)
    int delta = 0;
    int vpdiff = step >> 3;           // Baseline 1/8 step prevents zero-lock on tiny signals
    if (diff >= step) {
      delta |= 4;
      diff -= step;
      vpdiff += step;
    }
    step >>= 1;
    if (diff >= step) {
      delta |= 2;
      diff -= step;
      vpdiff += step;
    }
    step >>= 1;
    if (diff >= step) {
      delta |= 1;
      vpdiff += step;
    }

    // Update predictor using the same reconstructed step so encoder & decoder stay in sync
    if (sign) valpred -= vpdiff;
    else valpred += vpdiff;
    if (valpred > 32767) valpred = 32767;     // Clamp to signed 16-bit max
    else if (valpred < -32768) valpred = -32768; // Clamp to signed 16-bit min

    // Attach sign bit, adapt step-table index for next sample, and look up new step
    delta |= sign;
    index += k_adpcm_index_table[delta];
    if (index < 0) index = 0;
    if (index > 88) index = 88;
    step = k_adpcm_step_table[index];

    // Pack two 4-bit nibbles per byte (high nibble = sample i, low nibble = sample i+1)
    if (bufferstep) {
      out_byte = (uint8_t)((delta << 4) & 0xF0);
    } else {
      out[out_pos++] = out_byte | (uint8_t)(delta & 0x0F);
    }
    bufferstep = !bufferstep;
  }

  // Persist final state into caller's struct for the next mic chunk
  st->valprev = (int16_t)valpred;
  st->index = (uint8_t)index;
  return out_pos;
}

/*
 * Decodes an ADPCM packet (from adpcm_encode_packet or Python `audioop.lin2adpcm`)
 * back into 16-bit signed PCM samples in `pcm_out`.
 * Returns the number of decoded int16_t samples written.
 */
static inline size_t adpcm_decode_packet(const uint8_t *in, size_t in_len,
                                         int16_t *pcm_out) {
  if (in_len <= 4) return 0; // Must have 4-byte header + at least 1 audio byte

  // Restore exact predictor & step index from the packet's 4-byte header
  int valpred = (int16_t)((uint16_t)in[0] | ((uint16_t)in[1] << 8));
  int index = in[2];
  if (index < 0) index = 0;
  if (index > 88) index = 88;
  int step = k_adpcm_step_table[index];

  size_t sample_count = 0;
  for (size_t i = 4; i < in_len; i++) {
    uint8_t byte = in[i];
    // Unpack 2 samples per byte: nib=0 reads high nibble, nib=1 reads low nibble
    for (int nib = 0; nib < 2; nib++) {
      int delta = (nib == 0) ? ((byte >> 4) & 0x0F) : (byte & 0x0F);

      // Update step index for next sample (note: current sample still uses current `step`)
      index += k_adpcm_index_table[delta];
      if (index < 0) index = 0;
      if (index > 88) index = 88;

      // Reconstruct signed delta from bit 3 (sign) and bits 0..2 (magnitude)
      int sign = delta & 8;
      int mag = delta & 7;
      int vpdiff = step >> 3;
      if (mag & 4) vpdiff += step;
      if (mag & 2) vpdiff += step >> 1;
      if (mag & 1) vpdiff += step >> 2;

      // Apply delta and clamp to 16-bit PCM range [-32768, 32767]
      if (sign) valpred -= vpdiff;
      else valpred += vpdiff;
      if (valpred > 32767) valpred = 32767;
      else if (valpred < -32768) valpred = -32768;

      step = k_adpcm_step_table[index];       // Advance step size for next nibble
      pcm_out[sample_count++] = (int16_t)valpred; // Output decoded 16-bit PCM sample
    }
  }
  return sample_count;
}

#endif /* IMA_ADPCM_H */
