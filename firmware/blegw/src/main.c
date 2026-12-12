// blegw - generic BLE gateway node.
//
// Wi-Fi station (with a provisioning access point), passive BLE observer and scripted GATT client
// sessions (NimBLE), MQTT reporting (track rules, census, telemetry), HTTP status page + JSON API,
// OTA by upload or URL with automatic rollback, mDNS, optional solar/battery power management.
// This file: boot sequence, mDNS, SNTP, the post-OTA health check and the heartbeat log.

#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_app_desc.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "esp_netif_sntp.h"
#include "esp_timer.h"
#include "mdns.h"
#include "nvs_flash.h"
#include <sys/time.h>
#include "config.h"
#include "node.h"
#include "blegw_util.h"

static const char *TAG = "blegw";

char g_node_id[NODE_ID_LEN];

// ---- helpers -----------------------------------------------------------------

static void restart_cb(void *arg) { esp_restart(); }

void node_restart_later(uint32_t delay_ms)
{
    static esp_timer_handle_t t;
    if (!t) {
        const esp_timer_create_args_t a = {.callback = restart_cb, .name = "restart"};
        ESP_ERROR_CHECK(esp_timer_create(&a, &t));
    }
    ESP_LOGW(TAG, "restarting in %lu ms", (unsigned long)delay_ms);
    esp_timer_stop(t);
    esp_timer_start_once(t, (uint64_t)delay_ms * 1000);
}

const char *node_reset_reason_str(void)
{
    switch (esp_reset_reason()) {
    case ESP_RST_POWERON:   return "power_on";
    case ESP_RST_EXT:       return "external";
    case ESP_RST_SW:        return "software";
    case ESP_RST_PANIC:     return "panic";
    case ESP_RST_INT_WDT:   return "int_watchdog";
    case ESP_RST_TASK_WDT:  return "task_watchdog";
    case ESP_RST_WDT:       return "watchdog";
    case ESP_RST_DEEPSLEEP: return "deep_sleep";
    case ESP_RST_BROWNOUT:  return "brownout";
    case ESP_RST_SDIO:      return "sdio";
    default:                return "unknown";
    }
}

int64_t node_epoch_ms(void)
{
    struct timeval tv;
    gettimeofday(&tv, NULL);
    if (tv.tv_sec < 1700000000)      // not synced yet (the clock starts at 1970)
        return 0;
    return (int64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
}

bool node_time_synced(void) { return node_epoch_ms() != 0; }

static void start_sntp(void)
{
    // Runs before the web server and MQTT start, so nothing can change the config meanwhile.
    static char server[sizeof cfg_get()->ntp];      // SNTP keeps the pointer
    strlcpy(server, cfg_get()->ntp[0] ? cfg_get()->ntp : NODE_NTP_DEFAULT, sizeof server);
    esp_sntp_config_t sc = ESP_NETIF_SNTP_DEFAULT_CONFIG(server);
    sc.start = true;
    if (esp_netif_sntp_init(&sc) != ESP_OK)
        ESP_LOGW(TAG, "SNTP init failed");
    else
        ESP_LOGI(TAG, "SNTP using %s", server);
}

static void init_nvs(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_LOGW(TAG, "NVS partition was full or from a newer layout; erasing");
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
}

static void start_mdns(void)
{
    const esp_app_desc_t *app = esp_app_get_description();
    if (mdns_init() != ESP_OK) {
        ESP_LOGW(TAG, "mDNS init failed");
        return;
    }
    mdns_hostname_set(g_node_id);
    mdns_instance_name_set(g_node_id);
    mdns_txt_item_t txt[] = {
        {"id", g_node_id},
        {"fw", app->version},
        {"api", "/api/v1"},
    };
    mdns_service_add(NULL, "_http", "_tcp", 80, txt, 3);
    mdns_service_add(NULL, "_blegw", "_tcp", 80, txt, 3);
    ESP_LOGI(TAG, "mDNS: http://%s.local/", g_node_id);
}

// ---- entry point -------------------------------------------------------------

void app_main(void)
{
    init_nvs();
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(g_node_id, sizeof g_node_id, "blegw-%02x%02x%02x", mac[3], mac[4], mac[5]);

    const esp_app_desc_t *app = esp_app_get_description();
    const esp_partition_t *running = esp_ota_get_running_partition();
    ESP_LOGI(TAG, "==== %s  fw %s  (built %s %s, IDF %s)", g_node_id, app->version, app->date, app->time,
             app->idf_ver);
    ESP_LOGI(TAG, "reset reason: %s, running from %s%s", node_reset_reason_str(), running->label,
             ota_pending_verify() ? " (NEW IMAGE - pending verification)" : "");

    ESP_ERROR_CHECK(cfg_init());
    power_early();                    // may go straight back to deep sleep on a flat battery
    auth_init();
    ESP_ERROR_CHECK(wifi_mgr_start());
    start_mdns();
    start_sntp();
    if (ble_scan_start() != ESP_OK)
        ESP_LOGE(TAG, "BLE observer failed to start");
    else if (gatt_init() != ESP_OK)
        ESP_LOGE(TAG, "GATT sessions failed to start");
    ESP_ERROR_CHECK(web_start());
    if (mqtt_link_start() != ESP_OK)
        ESP_LOGE(TAG, "MQTT link failed to start");
    if (power_start() != ESP_OK)
        ESP_LOGE(TAG, "power management failed to start");

    // Health check for a freshly OTA'd image: it must reach Wi-Fi and serve HTTP within 2 minutes and,
    // when a broker is configured, then connect to MQTT within another 2 minutes. Otherwise it is
    // marked invalid and the bootloader goes back to the previous image.
    if (ota_pending_verify()) {
        bool ok = wifi_mgr_wait_connected(120000) && web_running();
        if (ok && cfg_get()->mqtt_uri[0]) {
            int64_t deadline = esp_timer_get_time() + 120 * 1000000LL;
            while (!mqtt_link_connected() && esp_timer_get_time() < deadline)
                vTaskDelay(pdMS_TO_TICKS(500));
            ok = mqtt_link_connected();
        }
        ota_confirm_or_rollback(ok);
    }

    // Heartbeat log line every 30 s.
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(30000));
        wifi_info_t w;
        ble_stats_t b;
        mqtt_info_t m;
        wifi_mgr_get_info(&w);
        ble_scan_get_stats(&b);
        mqtt_link_get_info(&m);
        ESP_LOGI(TAG, "up %llds heap %lu (min %lu) | wifi %s %s rssi %d%s | ble %lu adv/s, %u devices, %lu tracked "
                 "| mqtt %s, %lu sent",
                 esp_timer_get_time() / 1000000, (unsigned long)esp_get_free_heap_size(),
                 (unsigned long)esp_get_minimum_free_heap_size(), wifi_state_str(w.state), w.ip, w.rssi,
                 w.ap_active ? " +AP" : "", (unsigned long)b.adv_per_s, b.devices, (unsigned long)b.track_queued,
                 m.state, (unsigned long)m.published);
    }
}
