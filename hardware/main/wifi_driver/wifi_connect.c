#include "wifi_connect.h"
#include "captive_portal.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "esp_sntp.h"
#include <time.h>
#include <string.h>

static char s_target_ssid[33] = {0};
static char s_target_pass[65] = {0};
static bool s_has_saved_wifi = false;

static const char *TAG = "wifi_connect";

#define WIFI_CONNECTED_BIT BIT0
#define WIFI_FAIL_BIT      BIT1

static EventGroupHandle_t s_wifi_event_group = NULL;
static int s_retry_num = 0;
#define MAX_RETRY_COUNT 3

static void event_handler(void *arg, esp_event_base_t event_base,
                          int32_t event_id, void *event_data) {
  if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
    if (s_has_saved_wifi) {
      esp_wifi_connect();
    }
  } else if (event_base == WIFI_EVENT &&
             event_id == WIFI_EVENT_STA_DISCONNECTED) {
    wifi_event_sta_disconnected_t *dis =
        (wifi_event_sta_disconnected_t *)event_data;
    
    // Only attempt retry if not currently in captive portal setup mode
    if (captive_portal_is_active()) {
      return;
    }

    s_retry_num++;
    ESP_LOGW(TAG, "⚠️ [NETWORK_LOG] WIFI_DISCONNECTED | SSID: '%s' | Reason Code: %d | Retry: %d/%d",
             s_target_ssid, dis ? dis->reason : 0, s_retry_num, MAX_RETRY_COUNT);

    if (s_retry_num >= MAX_RETRY_COUNT) {
      ESP_LOGW(TAG, "❌ Wi-Fi '%s' unreachable after %d retries. Triggering SoftAP setup mode...",
               s_target_ssid, MAX_RETRY_COUNT);
      if (s_wifi_event_group) {
        xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
      }
      // Stop further STA reconnect attempts so it doesn't leak into SoftAP mode!
      esp_wifi_disconnect();
    } else {
      esp_wifi_connect();
    }
  } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
    ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;
    wifi_ap_record_t ap_info;
    int rssi = -50;
    if (esp_wifi_sta_get_ap_info(&ap_info) == ESP_OK) {
      rssi = ap_info.rssi;
    }
    ESP_LOGI(TAG, "📶 [NETWORK_LOG] WIFI_CONNECTED | SSID: '%s' | IP: " IPSTR " | Gateway: " IPSTR " | RSSI: %d dBm",
             s_target_ssid, IP2STR(&event->ip_info.ip), IP2STR(&event->ip_info.gw), rssi);
    s_retry_num = 0;
    if (s_wifi_event_group) {
      xEventGroupSetBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
    }

    // 🟢 Visual Indicator: Turn LEDs Green immediately to signal successful Wi-Fi connection
    extern void rgb_led_set_all(uint8_t r, uint8_t g, uint8_t b);
    rgb_led_set_all(0, 255, 0); // Solid Green

    // Synchronize Real-Time Clock with NTP in Indian Standard Time (IST, UTC+5:30)
    if (!esp_sntp_enabled()) {
      ESP_LOGI(TAG, "⏰ Initializing Real-Time Clock via SNTP for IST (UTC+5:30)...");
      esp_sntp_setoperatingmode(SNTP_OPMODE_POLL);
      esp_sntp_setservername(0, "pool.ntp.org");
      esp_sntp_setservername(1, "time.google.com");
      esp_sntp_init();
      setenv("TZ", "IST-5:30", 1);
      tzset();
    }
  }
}

esp_err_t wifi_init_sta(void) {
  // Initialize NVS
  esp_err_t ret = nvs_flash_init();
  if (ret == ESP_ERR_NVS_NO_FREE_PAGES ||
      ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
    ESP_ERROR_CHECK(nvs_flash_erase());
    ret = nvs_flash_init();
  }
  ESP_ERROR_CHECK(ret);

  if (!s_wifi_event_group) {
    s_wifi_event_group = xEventGroupCreate();
  }

  ESP_ERROR_CHECK(esp_netif_init());
  ESP_ERROR_CHECK(esp_event_loop_create_default());
  esp_netif_create_default_wifi_sta();

  wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
  ESP_ERROR_CHECK(esp_wifi_init(&cfg));

  esp_event_handler_instance_t instance_any_id;
  esp_event_handler_instance_t instance_got_ip;
  ESP_ERROR_CHECK(esp_event_handler_instance_register(
      WIFI_EVENT, ESP_EVENT_ANY_ID, &event_handler, NULL, &instance_any_id));
  ESP_ERROR_CHECK(esp_event_handler_instance_register(
      IP_EVENT, IP_EVENT_STA_GOT_IP, &event_handler, NULL, &instance_got_ip));

  // --- Read LAST-USED Wi-Fi from NVS storage partition ONLY ---
  s_has_saved_wifi = false;
  memset(s_target_ssid, 0, sizeof(s_target_ssid));
  memset(s_target_pass, 0, sizeof(s_target_pass));

  nvs_handle_t nvs_h;
  if (nvs_open("storage", NVS_READONLY, &nvs_h) == ESP_OK) {
    size_t ssid_len = sizeof(s_target_ssid);
    size_t pass_len = sizeof(s_target_pass);
    if (nvs_get_str(nvs_h, "wifi_ssid", s_target_ssid, &ssid_len) == ESP_OK &&
        strlen(s_target_ssid) > 0) {
      nvs_get_str(nvs_h, "wifi_pass", s_target_pass, &pass_len);
      s_has_saved_wifi = true;
      ESP_LOGI(TAG, "📂 Loaded last-used Wi-Fi from NVS: SSID='%s'", s_target_ssid);
    }
    nvs_close(nvs_h);
  }

  // If NO Wi-Fi is configured in NVS, fallback to Clinic Wi-Fi
  if (!s_has_saved_wifi) {
    ESP_LOGI(TAG, "ℹ️ No Wi-Fi credentials in NVS. Trying default Clinic Wi-Fi: '%s'...", CLINIC_WIFI_SSID);
    strncpy(s_target_ssid, CLINIC_WIFI_SSID, sizeof(s_target_ssid) - 1);
    strncpy(s_target_pass, CLINIC_WIFI_PASSWORD, sizeof(s_target_pass) - 1);
    s_has_saved_wifi = true;
  }

  // Configure Station interface to connect to saved Wi-Fi
  wifi_config_t wifi_config = {
      .sta = {
          .scan_method = WIFI_FAST_SCAN,
          .sort_method = WIFI_CONNECT_AP_BY_SIGNAL,
          .threshold.authmode = (strlen(s_target_pass) > 0) ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN,
          .pmf_cfg = {
              .capable = true,
              .required = false,
          },
          .sae_pwe_h2e = WPA3_SAE_PWE_UNSPECIFIED,
      },
  };
  strncpy((char *)wifi_config.sta.ssid, s_target_ssid, sizeof(wifi_config.sta.ssid) - 1);
  strncpy((char *)wifi_config.sta.password, s_target_pass, sizeof(wifi_config.sta.password) - 1);

  ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
  ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
  ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));
  ESP_ERROR_CHECK(esp_wifi_start());
  ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
  esp_wifi_set_max_tx_power(78); // Max transmission power ~20dBm

  ESP_LOGI(TAG, "Connecting to saved Wi-Fi '%s'...", s_target_ssid);

  // Wait for connection or failure (Max 10 seconds timeout)
  EventBits_t bits = xEventGroupWaitBits(s_wifi_event_group,
                                         WIFI_CONNECTED_BIT | WIFI_FAIL_BIT,
                                         pdFALSE, pdFALSE, pdMS_TO_TICKS(10000));

  if (bits & WIFI_CONNECTED_BIT) {
    ESP_LOGI(TAG, "✅ Rock-solid Wi-Fi link established with SSID: '%s'", s_target_ssid);
    return ESP_OK;
  }

  // If saved Wi-Fi failed and wasn't already the Clinic Wi-Fi, fallback to Clinic Wi-Fi
  if (strcmp(s_target_ssid, CLINIC_WIFI_SSID) != 0) {
    ESP_LOGW(TAG, "⚠️ Saved Wi-Fi '%s' not reachable. Attempting fallback to Clinic Wi-Fi '%s'...",
             s_target_ssid, CLINIC_WIFI_SSID);
    strncpy(s_target_ssid, CLINIC_WIFI_SSID, sizeof(s_target_ssid) - 1);
    strncpy(s_target_pass, CLINIC_WIFI_PASSWORD, sizeof(s_target_pass) - 1);
    strncpy((char *)wifi_config.sta.ssid, s_target_ssid, sizeof(wifi_config.sta.ssid) - 1);
    strncpy((char *)wifi_config.sta.password, s_target_pass, sizeof(wifi_config.sta.password) - 1);

    esp_wifi_disconnect();
    esp_wifi_set_config(WIFI_IF_STA, &wifi_config);
    esp_wifi_connect();

    bits = xEventGroupWaitBits(s_wifi_event_group,
                               WIFI_CONNECTED_BIT | WIFI_FAIL_BIT,
                               pdFALSE, pdFALSE, pdMS_TO_TICKS(10000));
    if (bits & WIFI_CONNECTED_BIT) {
      ESP_LOGI(TAG, "✅ Fallback to Clinic Wi-Fi '%s' successful! Updating NVS...", s_target_ssid);
      nvs_handle_t nvs_w;
      if (nvs_open("storage", NVS_READWRITE, &nvs_w) == ESP_OK) {
        nvs_set_str(nvs_w, "wifi_ssid", s_target_ssid);
        nvs_set_str(nvs_w, "wifi_pass", s_target_pass);
        nvs_commit(nvs_w);
        nvs_close(nvs_w);
      }
      return ESP_OK;
    }
  }

  // Wi-Fi connection failed: launch SoftAP setup mode safely on THIS task (avoids sys_evt stack overflow!)
  ESP_LOGW(TAG, "⚠️ Wi-Fi '%s' not reachable. Launching SoftAP Captive Portal: 'YHealth-Setup'...", s_target_ssid);
  extern void rgb_led_set_all(uint8_t r, uint8_t g, uint8_t b);
  rgb_led_set_all(0, 80, 200); // Solid Blue indicator for SoftAP setup mode
  
  // Stop STA connection attempts so SoftAP radio stays rock-solid on Channel 1
  esp_wifi_disconnect();
  captive_portal_start(NULL);
  
  // Wait for user to configure via phone and reboot
  while (captive_portal_is_active()) {
    vTaskDelay(pdMS_TO_TICKS(1000));
  }
  return ESP_OK;
}
