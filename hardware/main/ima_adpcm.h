#ifndef IMA_ADPCM_H
#define IMA_ADPCM_H

#include <stddef.h>
#include <stdint.h>

typedef struct {
  int16_t valprev;
  uint8_t index;
} adpcm_state_t;

static const int8_t k_adpcm_index_table[16] = {
    -1, -1, -1, -1, 2, 4, 6, 8,
    -1, -1, -1, -1, 2, 4, 6, 8,
};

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

/* Encodes n_samples (must be even) into [int16 valprev, uint8 index, 0] + packed nibbles (high nibble first, matching Python audioop). */
static inline size_t adpcm_encode_packet(const int16_t *pcm, size_t n_samples,
                                         uint8_t *out, adpcm_state_t *st) {
  int valpred = st->valprev;
  int index = st->index;
  if (index < 0) index = 0;
  if (index > 88) index = 88;

  out[0] = (uint8_t)(valpred & 0xFF);
  out[1] = (uint8_t)((valpred >> 8) & 0xFF);
  out[2] = (uint8_t)index;
  out[3] = 0;

  int step = k_adpcm_step_table[index];
  size_t out_pos = 4;
  uint8_t out_byte = 0;
  int bufferstep = 1; /* 1 = write high nibble first, 0 = write low nibble */

  for (size_t i = 0; i < n_samples; i++) {
    int diff = (int)pcm[i] - valpred;
    int sign = (diff < 0) ? 8 : 0;
    if (sign) diff = -diff;

    int delta = 0;
    int vpdiff = step >> 3;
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

    if (sign) valpred -= vpdiff;
    else valpred += vpdiff;
    if (valpred > 32767) valpred = 32767;
    else if (valpred < -32768) valpred = -32768;

    delta |= sign;
    index += k_adpcm_index_table[delta];
    if (index < 0) index = 0;
    if (index > 88) index = 88;
    step = k_adpcm_step_table[index];

    if (bufferstep) {
      out_byte = (uint8_t)((delta << 4) & 0xF0);
    } else {
      out[out_pos++] = out_byte | (uint8_t)(delta & 0x0F);
    }
    bufferstep = !bufferstep;
  }

  st->valprev = (int16_t)valpred;
  st->index = (uint8_t)index;
  return out_pos;
}

/* Decodes a packet produced by adpcm_encode_packet / Python audioop.lin2adpcm into int16 PCM samples. */
static inline size_t adpcm_decode_packet(const uint8_t *in, size_t in_len,
                                         int16_t *pcm_out) {
  if (in_len <= 4) return 0;
  int valpred = (int16_t)((uint16_t)in[0] | ((uint16_t)in[1] << 8));
  int index = in[2];
  if (index < 0) index = 0;
  if (index > 88) index = 88;
  int step = k_adpcm_step_table[index];

  size_t sample_count = 0;
  for (size_t i = 4; i < in_len; i++) {
    uint8_t byte = in[i];
    for (int nib = 0; nib < 2; nib++) {
      int delta = (nib == 0) ? ((byte >> 4) & 0x0F) : (byte & 0x0F);
      index += k_adpcm_index_table[delta];
      if (index < 0) index = 0;
      if (index > 88) index = 88;

      int sign = delta & 8;
      int mag = delta & 7;
      int vpdiff = step >> 3;
      if (mag & 4) vpdiff += step;
      if (mag & 2) vpdiff += step >> 1;
      if (mag & 1) vpdiff += step >> 2;

      if (sign) valpred -= vpdiff;
      else valpred += vpdiff;
      if (valpred > 32767) valpred = 32767;
      else if (valpred < -32768) valpred = -32768;

      step = k_adpcm_step_table[index];
      pcm_out[sample_count++] = (int16_t)valpred;
    }
  }
  return sample_count;
}

#endif /* IMA_ADPCM_H */
