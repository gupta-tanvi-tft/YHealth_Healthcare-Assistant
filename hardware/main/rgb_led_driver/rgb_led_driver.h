#pragma once

// ============================================================================
// rgb_led_driver.h — Thread-Safe Driver for the 7-LED WS2812 Ring/Strip
// ============================================================================
// Wraps ESP-IDF's `led_strip` RMT driver with a FreeRTOS mutex so multiple
// tasks (boot animation, conversation state LEDs, error blinks) can update LEDs
// safely without corrupting the hardware signal.
// ============================================================================

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "led_strip.h"

#ifdef __cplusplus
extern "C" {
#endif

void rgb_led_init(void);                                                  // Set up GPIO + RMT peripheral
void rgb_led_set_vu_meter(int level);                                     // Light 0..7 LEDs like a volume bar
void rgb_led_set_pixel(uint32_t index, uint8_t r, uint8_t g, uint8_t b); // Stage one LED color (needs refresh)
void rgb_led_set_all(uint8_t r, uint8_t g, uint8_t b);                   // Set all LEDs to one color & show immediately
void rgb_led_clear(void);                                                 // Turn all LEDs off
void rgb_led_refresh(void);                                               // Push staged pixel colors out to the LEDs

#ifdef __cplusplus
}
#endif
