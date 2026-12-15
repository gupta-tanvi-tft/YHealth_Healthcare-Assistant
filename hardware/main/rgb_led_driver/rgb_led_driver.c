// ============================================================================
// rgb_led_driver.c — WS2812 Addressable RGB LED Strip Driver
// ============================================================================
// Uses the ESP32-S3 RMT (Remote Control) hardware peripheral to send precise
// microsecond pulses to the WS2812 LEDs, protected by a mutex so two tasks
// never write to the LED strip at the exact same time.
// ============================================================================

#include "rgb_led_driver.h"
#include "led_config.h"
#include "esp_log.h"
#include "bsp_board.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

static const char *TAG = "rgb_led";
static led_strip_handle_t s_led_strip = NULL; // Handle to ESP-IDF's LED strip object
static SemaphoreHandle_t s_led_mutex = NULL;  // Mutex lock so only 1 task touches LEDs at a time

// Initialize the RMT hardware peripheral and clear all LEDs to off
void rgb_led_init(void)
{
    if (!s_led_mutex) {
        s_led_mutex = xSemaphoreCreateMutex(); // Create lock on first call
    }

    // Describe the physical LED strip (pin, count, chip type, color byte order)
    led_strip_config_t strip_config = {
        .strip_gpio_num = LED_STRIP_GPIO_PIN,
        .max_leds = LED_STRIP_LED_COUNT,
        .led_model = LED_MODEL_WS2812,
        .color_component_format = LED_STRIP_COLOR_COMPONENT_FMT_GRB,
        .flags = {
            .invert_out = false,
        }
    };

    // Configure the RMT timer (10 MHz clock gives 0.1 us timing precision)
    led_strip_rmt_config_t rmt_config = {
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .resolution_hz = 10 * 1000 * 1000,
        .mem_block_symbols = 0,
        .flags = {
            .with_dma = 0,
        }
    };

    ESP_ERROR_CHECK(led_strip_new_rmt_device(&strip_config, &rmt_config, &s_led_strip));
    led_strip_clear(s_led_strip); // Start with all LEDs turned off
    ESP_LOGI(TAG, "RGB LED Strip initialized (GPIO %d, %d LEDs)", LED_STRIP_GPIO_PIN, LED_STRIP_LED_COUNT);
}

// Set the color of a single LED in memory (call rgb_led_refresh() afterwards to display it)
void rgb_led_set_pixel(uint32_t index, uint8_t r, uint8_t g, uint8_t b)
{
    if (s_led_strip && index < LED_STRIP_LED_COUNT) {
        if (s_led_mutex && xSemaphoreTake(s_led_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
            led_strip_set_pixel(s_led_strip, index, r, g, b);
            xSemaphoreGive(s_led_mutex); // Always release the lock!
        }
    }
}

// Send all staged pixel colors out over the wire to light up the LEDs
void rgb_led_refresh(void)
{
    if (s_led_strip) {
        if (s_led_mutex && xSemaphoreTake(s_led_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
            led_strip_refresh(s_led_strip);
            xSemaphoreGive(s_led_mutex);
        }
    }
}

// Convenience helper: paint every LED the same (r, g, b) color and show it right away
void rgb_led_set_all(uint8_t r, uint8_t g, uint8_t b)
{
    if (!s_led_strip) return;
    if (s_led_mutex && xSemaphoreTake(s_led_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
        for (int i = 0; i < LED_STRIP_LED_COUNT; i++) {
            led_strip_set_pixel(s_led_strip, i, r, g, b);
        }
        led_strip_refresh(s_led_strip);
        xSemaphoreGive(s_led_mutex);
    }
}

// Turn every LED off immediately
void rgb_led_clear(void)
{
    if (s_led_strip) {
        if (s_led_mutex && xSemaphoreTake(s_led_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
            led_strip_clear(s_led_strip);
            xSemaphoreGive(s_led_mutex);
        }
    }
}

// Display a 0..7 bar-graph volume meter across the LED strip (green -> yellow -> red)
void rgb_led_set_vu_meter(int level)
{
    if (!s_led_strip) return;
    if (level < 0) level = 0;
    if (level > LED_STRIP_LED_COUNT) level = LED_STRIP_LED_COUNT;

    if (s_led_mutex && xSemaphoreTake(s_led_mutex, pdMS_TO_TICKS(50)) == pdTRUE) {
        for (int i = 0; i < LED_STRIP_LED_COUNT; i++) {
            if (i < level) {
                if (i < 4) {
                    // LEDs 0..3: Low volume color
                    led_strip_set_pixel(s_led_strip, i, HEX_R(LED_COLOR_VU_LOW), HEX_G(LED_COLOR_VU_LOW), HEX_B(LED_COLOR_VU_LOW));
                } else if (i < 6) {
                    // LEDs 4..5: Medium volume color
                    led_strip_set_pixel(s_led_strip, i, HEX_R(LED_COLOR_VU_MID), HEX_G(LED_COLOR_VU_MID), HEX_B(LED_COLOR_VU_MID));
                } else {
                    // LED 6: Peak/loud volume color
                    led_strip_set_pixel(s_led_strip, i, HEX_R(LED_COLOR_VU_HIGH), HEX_G(LED_COLOR_VU_HIGH), HEX_B(LED_COLOR_VU_HIGH));
                }
            } else {
                led_strip_set_pixel(s_led_strip, i, 0, 0, 0); // Turn off LEDs above current level
            }
        }
        led_strip_refresh(s_led_strip);
        xSemaphoreGive(s_led_mutex);
    }
}
