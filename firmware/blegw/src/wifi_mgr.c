// Wi-Fi station with automatic reconnect and a fallback provisioning access point.
//
// - Credentials live in NVS (namespace "wifi"), a flash partition that OTA updates and normal USB
//   flashing never touch, so a node keeps its Wi-Fi across firmware updates (only a full chip erase
//   clears it). With none stored, the node starts an open AP named
//   after its node id (e.g. "blegw-a1b2c3"); browse to http://192.168.4.1/ to enter them.
// - With credentials, it connects as a station and retries with backoff (1 s .. 30 s). If it has
//   not been connected for PROV_AP_DELAY_S, the provisioning AP comes up alongside the station
//   until the connection returns.
// - With a password stored the station insists on at least WPA2-PSK, so a fake open (or WEP/WPA)
//   network with the same SSID can't capture it. Only a network saved without a password is joined
//   open.

#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "nvs.h"
#include "node.h"
#include "blegw_util.h"

static const char *TAG = "wifi";

#define PROV_AP_DELAY_S   90
#define BACKOFF_MAX_MS    30000
#define CONNECTED_BIT     BIT0

static EventGroupHandle_t s_events;
static esp_netif_t *s_sta_netif;
static esp_timer_handle_t s_retry_timer, s_ap_timer;
static volatile wifi_state_t s_state = WIFI_STATE_IDLE;
static volatile bool s_ap_active;
static bool s_have_creds;
static uint32_t s_backoff_ms = 1000;
static uint32_t s_disconnects;
static int64_t s_connected_at_us;

const char *wifi_state_str(wifi_state_t s)
{
    switch (s) {
    case WIFI_STATE_IDLE:       return "unconfigured";
    case WIFI_STATE_CONNECTING: return "connecting";
    case WIFI_STATE_CONNECTED:  return "connected";
    }
    return "?";
}

static void ap_enable(bool on)
{
    if (on == s_ap_active)
        return;
    if (on) {
        ESP_LOGW(TAG, "starting provisioning AP \"%s\" -> http://192.168.4.1/", g_node_id);
        esp_wifi_set_mode(WIFI_MODE_APSTA);
        wifi_config_t ap = {0};
        strlcpy((char *)ap.ap.ssid, g_node_id, sizeof ap.ap.ssid);
        ap.ap.ssid_len = strlen(g_node_id);
        ap.ap.channel = 1;
        ap.ap.authmode = WIFI_AUTH_OPEN;
        ap.ap.max_connection = 2;
        esp_wifi_set_config(WIFI_IF_AP, &ap);
    } else {
        ESP_LOGI(TAG, "stopping provisioning AP");
        esp_wifi_set_mode(WIFI_MODE_STA);
    }
    s_ap_active = on;
}

static void retry_cb(void *arg)
{
    if (s_have_creds && s_state != WIFI_STATE_CONNECTED)
        esp_wifi_connect();
}

static void ap_timer_cb(void *arg)
{
    if (s_state != WIFI_STATE_CONNECTED)
        ap_enable(true);
}

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        if (s_have_creds) {
            s_state = WIFI_STATE_CONNECTING;
            esp_wifi_connect();
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *d = data;
        bool was_connected = (s_state == WIFI_STATE_CONNECTED);
        xEventGroupClearBits(s_events, CONNECTED_BIT);
        if (!s_have_creds)
            return;
        s_state = WIFI_STATE_CONNECTING;
        s_connected_at_us = 0;
        if (was_connected) {
            s_disconnects++;
            s_backoff_ms = 1000;
            esp_timer_stop(s_ap_timer);
            esp_timer_start_once(s_ap_timer, (uint64_t)PROV_AP_DELAY_S * 1000000);
        }
        ESP_LOGW(TAG, "disconnected (reason %d), retry in %lu ms", d->reason, (unsigned long)s_backoff_ms);
        esp_timer_stop(s_retry_timer);
        esp_timer_start_once(s_retry_timer, (uint64_t)s_backoff_ms * 1000);
        s_backoff_ms = s_backoff_ms * 2 > BACKOFF_MAX_MS ? BACKOFF_MAX_MS : s_backoff_ms * 2;
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STACONNECTED) {
        ESP_LOGI(TAG, "a client joined the provisioning AP");
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = data;
        ESP_LOGI(TAG, "connected, IP " IPSTR, IP2STR(&e->ip_info.ip));
        s_state = WIFI_STATE_CONNECTED;
        s_backoff_ms = 1000;
        s_connected_at_us = esp_timer_get_time();
        esp_timer_stop(s_ap_timer);
        ap_enable(false);
        xEventGroupSetBits(s_events, CONNECTED_BIT);
    }
}

static bool load_creds(wifi_config_t *cfg)
{
    nvs_handle_t h;
    bool ok = false;
    if (nvs_open("wifi", NVS_READONLY, &h) == ESP_OK) {
        size_t ls = sizeof cfg->sta.ssid, lp = sizeof cfg->sta.password;
        ok = nvs_get_str(h, "ssid", (char *)cfg->sta.ssid, &ls) == ESP_OK && cfg->sta.ssid[0];
        if (ok && nvs_get_str(h, "pass", (char *)cfg->sta.password, &lp) != ESP_OK)
            cfg->sta.password[0] = 0;
        nvs_close(h);
    }
    return ok;
}

esp_err_t wifi_mgr_set_credentials(const char *ssid, const char *pass)
{
    if (!ssid || !*ssid || strlen(ssid) > 32 || (pass && strlen(pass) > 63))
        return ESP_ERR_INVALID_ARG;
    nvs_handle_t h;
    esp_err_t err = nvs_open("wifi", NVS_READWRITE, &h);
    if (err != ESP_OK)
        return err;
    err = nvs_set_str(h, "ssid", ssid);
    if (err == ESP_OK)
        err = nvs_set_str(h, "pass", pass ? pass : "");
    if (err == ESP_OK)
        err = nvs_commit(h);
    nvs_close(h);
    ESP_LOGI(TAG, "stored credentials for \"%s\"", ssid);
    return err;
}

esp_err_t wifi_mgr_start(void)
{
    s_events = xEventGroupCreate();
    s_sta_netif = esp_netif_create_default_wifi_sta();
    esp_netif_create_default_wifi_ap();
    esp_netif_set_hostname(s_sta_netif, g_node_id);

    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));  // we keep credentials in our own NVS keys

    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_event, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_event, NULL, NULL));

    const esp_timer_create_args_t rt = {.callback = retry_cb, .name = "wifi_retry"};
    const esp_timer_create_args_t at = {.callback = ap_timer_cb, .name = "wifi_ap"};
    ESP_ERROR_CHECK(esp_timer_create(&rt, &s_retry_timer));
    ESP_ERROR_CHECK(esp_timer_create(&at, &s_ap_timer));

    wifi_config_t sta = {0};
    s_have_creds = load_creds(&sta);
    if (s_have_creds) {
        sta.sta.threshold.authmode = sta.sta.password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
        sta.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;           // pick the strongest AP for this SSID
        sta.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
        sta.sta.pmf_cfg.capable = true;
        ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
        ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &sta));
        esp_timer_start_once(s_ap_timer, (uint64_t)PROV_AP_DELAY_S * 1000000);
        ESP_LOGI(TAG, "connecting to \"%s\"", (char *)sta.sta.ssid);
    } else {
        ESP_LOGW(TAG, "no Wi-Fi credentials stored");
        ap_enable(true);
    }
    ESP_ERROR_CHECK(esp_wifi_start());
    return ESP_OK;
}

bool wifi_mgr_wait_connected(uint32_t timeout_ms)
{
    return xEventGroupWaitBits(s_events, CONNECTED_BIT, pdFALSE, pdTRUE, pdMS_TO_TICKS(timeout_ms)) & CONNECTED_BIT;
}

void wifi_mgr_get_info(wifi_info_t *out)
{
    memset(out, 0, sizeof *out);
    out->state = s_state;
    out->ap_active = s_ap_active;
    out->disconnects = s_disconnects;
    strcpy(out->ip, "0.0.0.0");
    if (s_state == WIFI_STATE_CONNECTED) {
        wifi_ap_record_t ap;
        if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
            strlcpy(out->ssid, (char *)ap.ssid, sizeof out->ssid);
            out->rssi = ap.rssi;
            out->channel = ap.primary;
        }
        esp_netif_ip_info_t ip;
        if (esp_netif_get_ip_info(s_sta_netif, &ip) == ESP_OK)
            snprintf(out->ip, sizeof out->ip, IPSTR, IP2STR(&ip.ip));
        out->connected_s = (uint32_t)((esp_timer_get_time() - s_connected_at_us) / 1000000);
    }
}

esp_err_t wifi_mgr_scan_json(char *buf, size_t len)
{
    wifi_scan_config_t sc = {.show_hidden = false};
    esp_err_t err = esp_wifi_scan_start(&sc, true);
    if (err != ESP_OK)
        return err;
    uint16_t n = 20;
    wifi_ap_record_t *recs = calloc(n, sizeof *recs);
    if (!recs)
        return ESP_ERR_NO_MEM;
    esp_wifi_scan_get_ap_records(&n, recs);
    size_t o = util_appendf(buf, len, 0, "[");
    for (int i = 0; i < n; i++) {
        char raw[33], ssid[33 * 6 + 1];
        memcpy(raw, recs[i].ssid, 32);
        raw[32] = 0;
        if (!raw[0])
            continue;
        util_json_escape(ssid, sizeof ssid, raw);     // keep the JSON valid whatever the SSID contains
        char item[sizeof ssid + 80];
        int k = snprintf(item, sizeof item, "%s{\"ssid\":\"%s\",\"rssi\":%d,\"channel\":%d,\"secure\":%s}",
                         o > 1 ? "," : "", ssid, recs[i].rssi, recs[i].primary,
                         recs[i].authmode == WIFI_AUTH_OPEN ? "false" : "true");
        if (k < 0 || o + k + 2 > len)                   // no room for it and the closing ']'
            break;
        o = util_appendf(buf, len, o, "%s", item);
    }
    util_appendf(buf, len, o, "]");
    free(recs);
    return ESP_OK;
}
