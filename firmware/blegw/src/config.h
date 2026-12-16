// Node configuration: local settings (broker, name) plus the server-pushed part (track rules,
// timing). Persisted as one JSON document in NVS ("cfg"/"json"), so it survives reboots and OTA.
#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"
#if __has_include("sdkconfig.h")     // absent in the host tests, which build as a classic ESP32
#include "sdkconfig.h"
#endif

// What differs between the supported chips: the pins ADC1 can read (ADC2 can't be used while Wi-Fi is
// on) and the BOOT button. GPIO0 is an ADC1 pin on the C3 too, but 0 means "not fitted" in the config.
#if CONFIG_IDF_TARGET_ESP32C3
#define ADC_PIN_MIN   1
#define ADC_PIN_MAX   4
#define BOOT_BTN_GPIO 9
#else
#define ADC_PIN_MIN   32
#define ADC_PIN_MAX   39
#define BOOT_BTN_GPIO 0
#endif

#define CFG_MAX_RULES 16
#define CFG_JSON_MAX  4000        // NVS string limit (including the terminator) for the stored JSON

typedef enum { REPORT_ALL = 0, REPORT_CHANGES = 1 } report_mode_t;

// A track rule matches when every criterion it sets matches (AND). Unset criteria are ignored.
typedef struct {
    report_mode_t report;
    bool has_addr;
    uint8_t addr[6];          // printed order (addr[0] is the first byte of "C0:FF:EE:...")
    char name[32];            // exact match, or prefix match when it ends with '*'
    uint8_t uuid_len;         // 0, 2 or 16: service UUID present in the advert's UUID lists
    uint8_t uuid[16];         // little-endian, as it appears on air
    bool has_svc_data;        // 16-bit service-data UUID (AD type 0x16)
    uint16_t svc_data_uuid;
    uint8_t match_len;        // optional byte match inside that service data (after the UUID)
    uint8_t match_off;
    uint8_t match[8];
    bool has_mfg;             // manufacturer-specific data company id (AD type 0xFF)
    uint16_t mfg_id;
    int8_t min_rssi;          // -127 = no limit
} track_rule_t;

// Solar/battery power management (power.c). Local-only: pins and divider ratios belong to the
// board's wiring, so the server's config topic never changes them. All off by default.
typedef struct {
    uint8_t batt_pin, panel_pin;   // ADC1 GPIO (ADC_PIN_MIN..MAX); 0 = not fitted
    float batt_ratio, panel_ratio; // divider: input volts per pin volt, e.g. 2.0 for 1M/1M
    bool sleep;                    // allow deep sleep (night / survival / eco modes); false = monitor only
    float dark_v, light_v;         // panel below dark_v = night; above light_v = day (hysteresis)
    float low_v, ok_v;             // battery below low_v = survival until it climbs past ok_v
    float crit_v;                  // battery below crit_v at boot: straight back to sleep, no radio
    uint16_t night_wake_min;       // night: wake every N min ...
    uint16_t survival_wake_min;    // survival: wake every N min ...
    uint16_t awake_s;              // ... and stay up this long to scan and report
    bool eco;                      // daytime on battery: deep sleep between check-ins instead of full mode
    uint16_t eco_wake_min;         // eco: wake every N min (and stay up awake_s) ...
    float eco_full_v;              // ... but run full while the panel is lit and the battery is at least this
                                   //     (charged: the panel's spare power would be wasted); 0 = never
    float eco_full_panel_v;        // ... and the panel above this (strong sun, not just "lit": a panel that
                                   //     can't carry a full-mode load would drain the battery)
} power_cfg_t;

typedef struct {
    // local (set on the node: web page or PUT /api/v1/config)
    char name[32];            // letters, digits, space, '_', '.', '-'
    char mqtt_uri[128];       // e.g. "mqtt://192.168.1.10:1883"; empty = MQTT off
    char mqtt_user[64];
    char mqtt_pass[64];
    char ntp[64];
    power_cfg_t power;
    // server-pushed (MQTT retained .../config, or PUT /api/v1/config)
    uint32_t version;
    uint16_t batch_ms;        // track-tier batching
    uint16_t census_s;        // 0 = census off
    uint16_t census_max;      // at most BLE_MAX_DEVICES (larger values are clamped)
    uint16_t telemetry_s;
    uint16_t scan_interval_ms, scan_window_ms;
    uint8_t nrules;
    track_rule_t rules[CFG_MAX_RULES];
} node_cfg_t;

esp_err_t cfg_init(void);                 // load from NVS (or defaults)
// Pointer to the live config. Another task may change it at any moment (cfg_apply_json), so only
// read a single scalar field through it; use cfg_snapshot() for strings, rules or several fields
// that must belong together.
const node_cfg_t *cfg_get(void);
void cfg_snapshot(node_cfg_t *out);       // consistent copy, taken under the config lock
uint32_t cfg_generation(void);            // incremented on every applied change (cheap "did it change?")
// Merge a JSON object into the config. Unknown keys are ignored; known keys with bad values fail
// the whole update (nothing applied). On success the config is saved and listeners are notified;
// if it can't be saved (flash error, or the result is larger than CFG_JSON_MAX) the previous config
// stays in force and the call fails.
// remote=true (the MQTT config topic) ignores the local-only keys: name, ntp, mqtt and power.
// *changed_mqtt is set when broker settings (or the name) changed. err gets a short reason on failure.
esp_err_t cfg_apply_json(const char *json, bool remote, bool *changed_mqtt, char *err, size_t err_len);
// Serialise the config (under the lock). mask=true replaces the MQTT password with "***". Caller
// frees with cJSON_free.
char *cfg_to_json(bool mask);
