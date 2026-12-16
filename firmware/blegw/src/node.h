// blegw - shared declarations between the firmware modules.
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"
#include "esp_http_server.h"

// ---- main.c ------------------------------------------------------------------
#define NODE_ID_LEN 16
extern char g_node_id[NODE_ID_LEN];        // "blegw-a1b2c3" (last 3 bytes of the Wi-Fi MAC)
void node_restart_later(uint32_t delay_ms);  // reboot after the current HTTP response has gone out
const char *node_reset_reason_str(void);

// ---- wifi_mgr.c ----------------------------------------------------------------
typedef enum {
    WIFI_STATE_IDLE = 0,       // no credentials stored
    WIFI_STATE_CONNECTING,
    WIFI_STATE_CONNECTED,
} wifi_state_t;

typedef struct {
    wifi_state_t state;
    bool ap_active;            // provisioning access point is up
    char ssid[33];
    char ip[16];
    int rssi;
    int channel;
    uint32_t disconnects;      // since boot
    uint32_t connected_s;      // seconds since the current connection came up (0 if down)
} wifi_info_t;

esp_err_t wifi_mgr_start(void);
bool wifi_mgr_wait_connected(uint32_t timeout_ms);
void wifi_mgr_get_info(wifi_info_t *out);
esp_err_t wifi_mgr_set_credentials(const char *ssid, const char *pass);
const char *wifi_state_str(wifi_state_t s);
// Writes a JSON array of nearby networks into buf. Blocks for ~2-3 s while scanning.
esp_err_t wifi_mgr_scan_json(char *buf, size_t len);

// ---- ble_scan.c ------------------------------------------------------------------
#define BLE_ADV_MAX      31
#define DEV_NAME_LEN     24
#define BLE_MAX_DEVICES  128       // device table size (also the most a census can list)

typedef struct {
    bool running;
    uint32_t adv_total;        // adverts received since boot
    uint32_t adv_per_s;        // over the last second
    uint16_t devices;          // entries in the table
    uint16_t capacity;
    uint32_t restarts;         // scan restarts (should stay 0)
    uint8_t track_rules;
    uint32_t track_queued;     // track-tier samples queued for MQTT
    uint32_t track_dropped;    // ... lost because the queue was full
} ble_stats_t;

// One advert that matched a track rule. addr is in printed order.
typedef struct {
    uint8_t addr[6];
    uint8_t addr_type;
    int8_t rssi;
    uint8_t plen;              // 0 unless the payload changed since it was last reported
    uint8_t p[BLE_ADV_MAX];
    uint32_t hash;
    int64_t t_us;              // esp_timer time
} track_sample_t;

// Census line: one device heard since the previous census.
typedef struct {
    uint16_t idx;              // internal
    uint8_t addr[6];
    uint8_t addr_type, adv_type;
    int8_t rssi, rmin, rmax;
    bool tracked;
    uint32_t n;                // adverts in this window
    uint32_t age_ms;
    uint32_t hash;
    uint8_t plen;              // 0 unless the payload changed since the last census
    uint8_t p[BLE_ADV_MAX];
    char name[DEV_NAME_LEN + 1];
} census_entry_t;

// The functions below are safe to call when ble_scan_start failed: they then report nothing.
esp_err_t ble_scan_start(void);
void ble_scan_resync(void);      // resend every device's payload once (server lost its state)
void ble_scan_apply_cfg(void);   // re-read track rules and scan timing from config
void ble_scan_get_stats(ble_stats_t *out);
// Wait up to wait_ms for the first sample, then take whatever else is queued (up to max).
int ble_scan_track_drain(track_sample_t *out, int max, uint32_t wait_ms);
// Devices heard since the last census, strongest first, at most max. Closes their census window.
// Returns how many, with the list in *out (free() it); -1 = out of memory, nothing was closed.
int ble_scan_census(census_entry_t **out, int max);
const char *ble_addr_type_str(uint8_t t);  // "public", "random", ...
bool ble_scan_ready(void);                 // NimBLE host synced
uint8_t ble_scan_own_addr_type(void);
void ble_scan_pause(void);                 // stop scanning (a connection is about to be made)
void ble_scan_resume(void);                // scan again (idempotent)
int32_t ble_scan_age_ms(const uint8_t addr[6]);   // ms since addr (printed order) was heard, -1 = never
// Streams the device table as a JSON array using chunked HTTP. Entries older than max_age_s are skipped.
esp_err_t ble_scan_send_devices_json(httpd_req_t *req, uint32_t max_age_s);

// ---- gatt.c ------------------------------------------------------------------
// Scripted GATT client sessions. One at a time. The request is JSON:
//   {"session":"id","ttl_s":15,"connect_ms":5000,"target":{"addr":"C0:FF:EE:00:00:01","type":"random"},
//    "script":[{"op":"read","chr":"2a19"},{"op":"wait","ms":500}]}
// done() gets the result JSON exactly once, possibly before gatt_submit returns (rejections).
typedef void (*gatt_done_fn)(const char *result_json, void *arg);
typedef struct {
    uint32_t sessions, ok, failed, rejected;
} gatt_stats_t;
esp_err_t gatt_init(void);
void gatt_submit(const char *json, gatt_done_fn done, void *arg);
bool gatt_active(void);
void gatt_get_stats(gatt_stats_t *out);

// ---- ota.c -------------------------------------------------------------------
esp_err_t ota_register_handlers(httpd_handle_t srv);
// Background download + install + reboot. sha256: 64 hex digits of the image file, or NULL/"" to
// skip the check. ESP_ERR_INVALID_STATE = an update is already running, ESP_ERR_INVALID_ARG = bad
// url or sha256.
esp_err_t ota_start_url(const char *url, const char *sha256);
// After an OTA reboot the new image is "pending verify". Call once the node has proven itself.
void ota_confirm_or_rollback(bool healthy);
bool ota_pending_verify(void);
const char *ota_status_str(void);
bool ota_busy(void);                        // an image is being received or downloaded

// ---- mqtt_link.c ---------------------------------------------------------------
typedef struct {
    const char *state;         // "off", "connecting", "connected", "error"
    uint32_t connected_s;
    uint32_t connects, published, publish_failed;
    uint32_t seq;              // last track batch sequence number
    char last_error[64];
} mqtt_info_t;

esp_err_t mqtt_link_start(void);     // (re)start from the current config; no-op if no broker set
void mqtt_link_get_info(mqtt_info_t *out);
bool mqtt_link_connected(void);
// Publish a retained status (e.g. {"state":"sleeping",...}), wait up to wait_ms for the broker to
// acknowledge it, then disconnect cleanly so the last will ("offline") is not sent. For deep sleep.
void mqtt_link_sleep(const char *status_json, int len, uint32_t wait_ms);

// ---- time (main.c) -------------------------------------------------------------
bool node_time_synced(void);
int64_t node_epoch_ms(void);         // 0 until SNTP has synced

// ---- auth.c ------------------------------------------------------------------
#define AUTH_TOKEN_MIN 32
#define AUTH_TOKEN_MAX 128
esp_err_t auth_init(void);                  // load the token hash; start the BOOT-button reset watcher
bool auth_claimed(void);                    // true once the node has been adopted (token set)
// A claim may be attempted: the node is adopted (re-key with the current token) or booted less
// than 30 minutes ago.
bool auth_claim_open(void);
bool auth_token_valid(const char *tok);     // length and character checks
bool auth_ok(httpd_req_t *req);             // unclaimed, or the request carries the right bearer token
bool auth_check(httpd_req_t *req);          // auth_ok, else sends 401 and returns false
esp_err_t auth_set_token(const char *tok);  // store SHA-256(tok); the API requires it from now on

// ---- power.c -----------------------------------------------------------------
// Solar/battery power management (battery + panel voltage; eco, night and survival deep sleep).
// Modes: "off" (nothing fitted), "full", "eco", "night", "survival".
void power_early(void);              // after cfg_init, before the radios: first readings, critical-battery sleep
esp_err_t power_start(void);
void power_apply_cfg(void);          // config changed: re-read pins
uint32_t power_stay_awake(uint32_t minutes);   // hold off sleep (0 cancels); returns the minutes granted
int power_json(char *buf, size_t len);         // the info as a JSON object
int power_adc_scan_json(char *buf, size_t len); // diagnostic: every ADC1 pin, raw + mV

// ---- web.c -------------------------------------------------------------------
esp_err_t web_start(void);
bool web_running(void);
esp_err_t web_send_json(httpd_req_t *req, const char *status, const char *json);
esp_err_t web_send_error(httpd_req_t *req, const char *status, const char *msg);   // msg is escaped
// Read the whole request body into buf (NUL-terminated, at most max-1 bytes). On a missing, oversize
// or interrupted body it sends the error response itself (usage = what the body should be) and
// returns -1; the handler then just returns ESP_OK.
int web_read_body(httpd_req_t *req, char *buf, size_t max, const char *usage);
