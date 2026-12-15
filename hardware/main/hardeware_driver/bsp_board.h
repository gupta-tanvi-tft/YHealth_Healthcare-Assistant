#pragma once

// ============================================================================
// bsp_board.h — Hardware Pinout & Audio/Button Driver Interface
// ============================================================================
// Defines which ESP32-S3 GPIO pins connect to the I2C control bus, I2S digital
// audio bus, RGB LED strip, and exposes functions to init audio, read mic data,
// change speaker volume, and read the hardware buttons.
// ============================================================================

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "driver/i2s_common.h"
#include "driver/i2s_std.h"
#include "driver/i2s_tdm.h"


#include "esp_idf_version.h"
#include "soc/soc_caps.h"


#include "esp_codec_dev.h"
#include "esp_codec_dev_defaults.h"
#include "esp_codec_dev_os.h"
#include "sdkconfig.h"

#ifdef __cplusplus
extern "C" {
#endif

// I2C Bus (used to talk to mic ADC, speaker DAC, and TCA9555 button/amp chip)
#define I2C_NUM (0)
#define GPIO_I2C_SCL (GPIO_NUM_10)
#define GPIO_I2C_SDA (GPIO_NUM_11)

// I2S Digital Audio Bus (streams raw audio samples to/from speaker and mics)
#define FUNC_I2S_EN (1)
#define GPIO_I2S_LRCK (GPIO_NUM_14) // Left/Right Word Clock
#define GPIO_I2S_MCLK (GPIO_NUM_12) // Master Clock
#define GPIO_I2S_SCLK (GPIO_NUM_13) // Bit Clock
#define GPIO_I2S_SDIN (GPIO_NUM_15) // Audio IN from microphones (ES7210)
#define GPIO_I2S_DOUT (GPIO_NUM_16) // Audio OUT to speaker (ES8311)

#define RECORD_VOLUME                                                          \
  (34.5) // High far-field mic gain in dB (paired with AEC_NLP_LEVEL_AGGR for 50cm+ barge-in)
#define PLAYER_VOLUME (40) // Default speaker volume (0..100%)

#define LED_STRIP_GPIO_PIN 38 // Data pin for the 7-LED WS2812 strip
#define LED_STRIP_LED_COUNT 7 // Total number of LEDs on the board

// Initialize I2C, TCA9555 amplifier, I2S bus, mic ADC, and speaker DAC
esp_err_t esp_board_init(uint32_t sample_rate, int channel_format,
                         int bits_per_chan);
// Read raw audio bytes from the microphone ADC into `buffer`
esp_err_t esp_get_feed_data(bool is_get_raw_channel, int16_t *buffer,
                            int buffer_len);
// Returns how many ADC channels the board reads (4)
int esp_get_feed_channel(void);
// Set speaker output volume (0 to 100%)
esp_err_t bsp_board_set_volume(int volume);
// Get current speaker output volume (0 to 100%)
int bsp_board_get_volume(void);
// Read the 16 input bits from the TCA9555 chip (buttons are active-LOW: 0 =
// pressed)
uint16_t bsp_board_read_tca9555_inputs(void);

// Return handles so main.c can access the I2C bus or write audio directly to
// `play_dev`
i2c_master_bus_handle_t esp_ret_i2c_handle(void);
esp_codec_dev_handle_t esp_ret_play_dev(void);

#ifdef __cplusplus
}
#endif
