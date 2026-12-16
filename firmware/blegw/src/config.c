// Node configuration: parse / validate / persist. See config.h.

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "cJSON.h"
#include "esp_log.h"
#include "nvs.h"
#include "config.h"
#include "node.h"
#include "blegw_util.h"

static const char *TAG = "cfg";

static node_cfg_t s_cfg;
static SemaphoreHandle_t s_lock;
static volatile uint32_t s_gen;

// Where a JSON document comes from. STORED is the copy saved in NVS by this or an older firmware:
// checks added since then must not throw it away (that would lose the broker login), so they
// repair the value instead of rejecting the whole config.
typedef enum { SRC_LOCAL, SRC_REMOTE, SRC_STORED } cfg_src_t;

static void set_defaults(node_cfg_t *c)
{
    memset(c, 0, sizeof *c);
    strlcpy(c->ntp, NODE_NTP_DEFAULT, sizeof c->ntp);
    c->batch_ms = 300;
    c->census_s = 15;
    c->census_max = BLE_MAX_DEVICES;
    c->telemetry_s = 30;
    c->scan_interval_ms = 50;
    c->scan_window_ms = 30;
    power_cfg_t *p = &c->power;     // pins 0 = nothing fitted: power management does nothing
    p->batt_ratio = 2.0f;            // 1M / 1M
    p->panel_ratio = 4.03f;          // 1M / 330k
    p->dark_v = 1.0f;
    p->light_v = 3.0f;
    p->low_v = 3.45f;
    p->ok_v = 3.70f;
    p->crit_v = 3.30f;
    p->night_wake_min = 15;
    p->survival_wake_min = 60;
    p->awake_s = 40;
    p->eco = false;
    p->eco_wake_min = 5;
    p->eco_full_v = 4.15f;
    p->eco_full_panel_v = 6.0f;
}

const node_cfg_t *cfg_get(void) { return &s_cfg; }

uint32_t cfg_generation(void) { return s_gen; }

void cfg_snapshot(node_cfg_t *out)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    *out = s_cfg;
    xSemaphoreGive(s_lock);
}

// ---- uuid helpers ----------------------------------------------------------------

// "fe95" -> 2 bytes LE; "20130001-0719-4b6e-be5d-158ab92fa5a4" -> 16 bytes LE (as on air).
static int parse_uuid_le(const char *s, uint8_t *le)
{
    uint8_t be[16];
    int n = util_parse_uuid(s, be);
    for (int i = 0; i < n; i++)
        le[i] = be[n - 1 - i];
    return n;
}

static void uuid_to_str(const uint8_t *le, int n, char *out)
{
    char *p = out;
    for (int i = n - 1; i >= 0; i--) {
        p += sprintf(p, "%02x", le[i]);
        int k = n - 1 - i;   // bytes written so far - 1
        if (n == 16 && (k == 3 || k == 5 || k == 7 || k == 9))
            *p++ = '-';
    }
    *p = 0;
}

// ---- rules -------------------------------------------------------------------------

static bool parse_rule(const cJSON *j, track_rule_t *r, char *err, size_t el)
{
    memset(r, 0, sizeof *r);
    r->min_rssi = -127;
    if (!cJSON_IsObject(j)) {
        snprintf(err, el, "track rule must be an object");
        return false;
    }
    int criteria = 0;
    const cJSON *v;
    if ((v = cJSON_GetObjectItem(j, "addr"))) {
        if (!cJSON_IsString(v) || util_parse_hex(v->valuestring, r->addr, 6) != 6) {
            snprintf(err, el, "bad addr");
            return false;
        }
        r->has_addr = true;
        criteria++;
    }
    if ((v = cJSON_GetObjectItem(j, "name"))) {
        if (!cJSON_IsString(v) || !v->valuestring[0] || strlen(v->valuestring) >= sizeof r->name) {
            snprintf(err, el, "bad name");
            return false;
        }
        strlcpy(r->name, v->valuestring, sizeof r->name);
        criteria++;
    }
    if (cJSON_GetObjectItem(j, "name_re")) {
        snprintf(err, el, "name_re not supported; use name with optional trailing *");
        return false;
    }
    if ((v = cJSON_GetObjectItem(j, "uuid"))) {
        int n = cJSON_IsString(v) ? parse_uuid_le(v->valuestring, r->uuid) : -1;
        if (n < 0) {
            snprintf(err, el, "bad uuid (16- or 128-bit)");
            return false;
        }
        r->uuid_len = (uint8_t)n;
        criteria++;
    }
    if ((v = cJSON_GetObjectItem(j, "svc_data_uuid"))) {
        uint8_t le[16];
        if (!cJSON_IsString(v) || parse_uuid_le(v->valuestring, le) != 2) {
            snprintf(err, el, "bad svc_data_uuid (16-bit)");
            return false;
        }
        r->has_svc_data = true;
        r->svc_data_uuid = le[0] | le[1] << 8;
        criteria++;
        const cJSON *m = cJSON_GetObjectItem(j, "data_match");
        if (m) {
            const cJSON *off = cJSON_GetObjectItem(m, "offset"), *hex = cJSON_GetObjectItem(m, "hex");
            int n = cJSON_IsString(hex) ? util_parse_hex(hex->valuestring, r->match, sizeof r->match) : -1;
            if (!cJSON_IsNumber(off) || off->valueint < 0 || off->valueint > 24 || n <= 0) {
                snprintf(err, el, "bad data_match");
                return false;
            }
            r->match_off = (uint8_t)off->valueint;
            r->match_len = (uint8_t)n;
        }
    }
    if ((v = cJSON_GetObjectItem(j, "mfg"))) {
        uint8_t b[2];
        if (cJSON_IsNumber(v) && v->valueint >= 0 && v->valueint <= 0xFFFF) {
            r->mfg_id = (uint16_t)v->valueint;
        } else if (cJSON_IsString(v) && util_parse_hex(v->valuestring, b, 2) == 2) {
            r->mfg_id = b[0] << 8 | b[1];
        } else {
            snprintf(err, el, "bad mfg (company id)");
            return false;
        }
        r->has_mfg = true;
        criteria++;
    }
    if ((v = cJSON_GetObjectItem(j, "min_rssi"))) {
        if (!cJSON_IsNumber(v) || v->valueint < -127 || v->valueint > 20) {
            snprintf(err, el, "bad min_rssi");
            return false;
        }
        r->min_rssi = (int8_t)v->valueint;
    }
    if ((v = cJSON_GetObjectItem(j, "report"))) {
        if (cJSON_IsString(v) && strcmp(v->valuestring, "all") == 0) {
            r->report = REPORT_ALL;
        } else if (cJSON_IsString(v) && strcmp(v->valuestring, "changes") == 0) {
            r->report = REPORT_CHANGES;
        } else {
            snprintf(err, el, "report must be \"all\" or \"changes\"");
            return false;
        }
    }
    if (!criteria) {
        snprintf(err, el, "track rule needs at least one of addr/name/uuid/svc_data_uuid/mfg");
        return false;
    }
    return true;
}

static cJSON *rule_to_json(const track_rule_t *r)
{
    cJSON *j = cJSON_CreateObject();
    char buf[48];
    if (r->has_addr) {
        util_fmt_mac(buf, r->addr);
        cJSON_AddStringToObject(j, "addr", buf);
    }
    if (r->name[0])
        cJSON_AddStringToObject(j, "name", r->name);
    if (r->uuid_len) {
        uuid_to_str(r->uuid, r->uuid_len, buf);
        cJSON_AddStringToObject(j, "uuid", buf);
    }
    if (r->has_svc_data) {
        snprintf(buf, sizeof buf, "%04x", r->svc_data_uuid);
        cJSON_AddStringToObject(j, "svc_data_uuid", buf);
        if (r->match_len) {
            cJSON *m = cJSON_AddObjectToObject(j, "data_match");
            cJSON_AddNumberToObject(m, "offset", r->match_off);
            for (int i = 0; i < r->match_len; i++)
                sprintf(buf + 2 * i, "%02x", r->match[i]);
            cJSON_AddStringToObject(m, "hex", buf);
        }
    }
    if (r->has_mfg) {
        snprintf(buf, sizeof buf, "%04x", r->mfg_id);
        cJSON_AddStringToObject(j, "mfg", buf);
    }
    if (r->min_rssi > -127)
        cJSON_AddNumberToObject(j, "min_rssi", r->min_rssi);
    cJSON_AddStringToObject(j, "report", r->report == REPORT_ALL ? "all" : "changes");
    return j;
}

// ---- apply / serialise -------------------------------------------------------------

static bool get_str(const cJSON *o, const char *key, char *dst, size_t len, char *err, size_t el)
{
    const cJSON *v = cJSON_GetObjectItem(o, key);
    if (!v)
        return true;
    if (!cJSON_IsString(v) || strlen(v->valuestring) >= len) {
        snprintf(err, el, "bad %s", key);
        return false;
    }
    strlcpy(dst, v->valuestring, len);
    return true;
}

static bool get_u16(const cJSON *o, const char *key, uint16_t *dst, int lo, int hi, char *err, size_t el)
{
    const cJSON *v = cJSON_GetObjectItem(o, key);
    if (!v)
        return true;
    if (!cJSON_IsNumber(v) || v->valueint < lo || v->valueint > hi) {
        snprintf(err, el, "%s must be %d..%d", key, lo, hi);
        return false;
    }
    *dst = (uint16_t)v->valueint;
    return true;
}

static bool get_float(const cJSON *o, const char *key, float *dst, float lo, float hi, char *err, size_t el)
{
    const cJSON *v = cJSON_GetObjectItem(o, key);
    if (!v)
        return true;
    if (!cJSON_IsNumber(v) || !(v->valuedouble >= lo && v->valuedouble <= hi)) {
        snprintf(err, el, "%s must be %g..%g", key, lo, hi);
        return false;
    }
    *dst = (float)v->valuedouble;
    return true;
}

static bool get_adc_pin(const cJSON *o, uint8_t *dst, char *err, size_t el)
{
    const cJSON *v = cJSON_GetObjectItem(o, "pin");
    if (!v)
        return true;
    // ADC1 only: ADC2 can't be read while Wi-Fi is on.
    if (!cJSON_IsNumber(v) || (v->valueint != 0 && (v->valueint < ADC_PIN_MIN || v->valueint > ADC_PIN_MAX))) {
        snprintf(err, el, "power pin must be 0 (none) or an ADC1 GPIO %d..%d", ADC_PIN_MIN, ADC_PIN_MAX);
        return false;
    }
    *dst = (uint8_t)v->valueint;
    return true;
}

static bool name_char_ok(char c)
{
    return isalnum((unsigned char)c) || c == ' ' || c == '_' || c == '.' || c == '-';
}

// "power": {"batt":{"pin":35,"ratio":2.0}, "panel":{"pin":34,"ratio":4.03,"dark_v":1.0,"light_v":3.0},
//           "sleep":false, "low_v":3.45, "ok_v":3.7, "crit_v":3.3,
//           "night_wake_min":15, "survival_wake_min":60, "awake_s":40,
//           "eco":false, "eco_wake_min":5, "eco_full_v":4.15, "eco_full_panel_v":6.0}
static bool apply_power(power_cfg_t *p, const cJSON *j, char *err, size_t el)
{
    if (!cJSON_IsObject(j)) {
        snprintf(err, el, "power must be an object");
        return false;
    }
    const cJSON *v;
    if ((v = cJSON_GetObjectItem(j, "batt"))) {
        if (!cJSON_IsObject(v) || !get_adc_pin(v, &p->batt_pin, err, el) ||
            !get_float(v, "ratio", &p->batt_ratio, 1.0f, 20.0f, err, el))
            return false;
    }
    if ((v = cJSON_GetObjectItem(j, "panel"))) {
        if (!cJSON_IsObject(v) || !get_adc_pin(v, &p->panel_pin, err, el) ||
            !get_float(v, "ratio", &p->panel_ratio, 1.0f, 20.0f, err, el) ||
            !get_float(v, "dark_v", &p->dark_v, 0.0f, 30.0f, err, el) ||
            !get_float(v, "light_v", &p->light_v, 0.0f, 30.0f, err, el))
            return false;
    }
    if ((v = cJSON_GetObjectItem(j, "sleep"))) {
        if (!cJSON_IsBool(v)) {
            snprintf(err, el, "power.sleep must be true or false");
            return false;
        }
        p->sleep = cJSON_IsTrue(v);
    }
    if ((v = cJSON_GetObjectItem(j, "eco"))) {
        if (!cJSON_IsBool(v)) {
            snprintf(err, el, "power.eco must be true or false");
            return false;
        }
        p->eco = cJSON_IsTrue(v);
    }
    if (!get_float(j, "low_v", &p->low_v, 2.5f, 15.0f, err, el) || !get_float(j, "ok_v", &p->ok_v, 2.5f, 15.0f, err, el) ||
        !get_float(j, "crit_v", &p->crit_v, 2.5f, 15.0f, err, el) ||
        !get_u16(j, "night_wake_min", &p->night_wake_min, 1, 240, err, el) ||
        !get_u16(j, "survival_wake_min", &p->survival_wake_min, 5, 720, err, el) ||
        !get_u16(j, "awake_s", &p->awake_s, 20, 600, err, el) ||
        !get_u16(j, "eco_wake_min", &p->eco_wake_min, 2, 60, err, el) ||
        !get_float(j, "eco_full_v", &p->eco_full_v, 0.0f, 15.0f, err, el) ||
        !get_float(j, "eco_full_panel_v", &p->eco_full_panel_v, 0.0f, 30.0f, err, el))
        return false;
    if (p->eco_full_v != 0.0f && p->eco_full_v <= p->ok_v) {
        snprintf(err, el, "power.eco_full_v must be 0 (never) or above ok_v");
        return false;
    }
    if (p->light_v <= p->dark_v || p->ok_v <= p->low_v || p->crit_v >= p->low_v) {
        snprintf(err, el, "power thresholds need dark_v < light_v and crit_v < low_v < ok_v");
        return false;
    }
    if (p->sleep && !p->batt_pin) {
        snprintf(err, el, "power.sleep needs a battery pin");
        return false;
    }
    return true;
}

static bool apply(node_cfg_t *c, const cJSON *j, cfg_src_t src, char *err, size_t el)
{
    if (!cJSON_IsObject(j)) {
        snprintf(err, el, "config must be a JSON object");
        return false;
    }
    const bool local = src != SRC_REMOTE;
    const cJSON *v;
    // Broker settings, name, NTP and power are local: never taken from the MQTT config topic.
    if (local && (!get_str(j, "name", c->name, sizeof c->name, err, el) ||
                  !get_str(j, "ntp", c->ntp, sizeof c->ntp, err, el)))
        return false;
    for (char *p = c->name; *p; p++) {
        if (name_char_ok(*p))
            continue;
        if (src != SRC_STORED) {
            snprintf(err, el, "name may only contain letters, digits, space and _ . -");
            return false;
        }
        *p = '_';                     // saved by an older firmware: repair rather than reject
    }
    if (local && (v = cJSON_GetObjectItem(j, "mqtt"))) {
        if (!cJSON_IsObject(v) || !get_str(v, "uri", c->mqtt_uri, sizeof c->mqtt_uri, err, el) ||
            !get_str(v, "user", c->mqtt_user, sizeof c->mqtt_user, err, el))
            return false;
        const cJSON *p = cJSON_GetObjectItem(v, "pass");
        // The page echoes "***" for a stored password; only a real value replaces it.
        if (p && !(cJSON_IsString(p) && strcmp(p->valuestring, "***") == 0) &&
            !get_str(v, "pass", c->mqtt_pass, sizeof c->mqtt_pass, err, el))
            return false;
        // No TLS support (no room for a TLS session next to BLE and Wi-Fi), so only mqtt:// is accepted
        // when a URI is set. An mqtts:// URI saved by an older firmware is kept; mqtt_link reports it as
        // an error instead of connecting.
        if (src != SRC_STORED && cJSON_GetObjectItem(v, "uri") && c->mqtt_uri[0] &&
            strncmp(c->mqtt_uri, "mqtt://", 7) != 0) {
            snprintf(err, el, "mqtt.uri must start with mqtt:// (mqtts:// is not supported)");
            return false;
        }
    }
    if (local && (v = cJSON_GetObjectItem(j, "power")) && !apply_power(&c->power, v, err, el))
        return false;
    if ((v = cJSON_GetObjectItem(j, "version"))) {
        if (!cJSON_IsNumber(v) || !(v->valuedouble >= 0 && v->valuedouble <= 4294967295.0)) {
            snprintf(err, el, "bad version");
            return false;
        }
        c->version = (uint32_t)v->valuedouble;
    }
    if (!get_u16(j, "batch_ms", &c->batch_ms, 50, 5000, err, el) ||
        !get_u16(j, "census_s", &c->census_s, 0, 3600, err, el) ||
        !get_u16(j, "census_max", &c->census_max, 1, 1000, err, el) ||
        !get_u16(j, "telemetry_s", &c->telemetry_s, 5, 3600, err, el))
        return false;
    // The census can't list more devices than the table holds. Larger values (older firmware and
    // servers used 200) are accepted and clamped rather than rejected.
    if (c->census_max > BLE_MAX_DEVICES)
        c->census_max = BLE_MAX_DEVICES;
    if ((v = cJSON_GetObjectItem(j, "scan"))) {
        if (!cJSON_IsObject(v) || !get_u16(v, "interval_ms", &c->scan_interval_ms, 10, 10000, err, el) ||
            !get_u16(v, "window_ms", &c->scan_window_ms, 10, 10000, err, el))
            return false;
        if (c->scan_window_ms > c->scan_interval_ms) {
            snprintf(err, el, "scan.window_ms must be <= interval_ms");
            return false;
        }
    }
    if ((v = cJSON_GetObjectItem(j, "track"))) {
        if (!cJSON_IsArray(v) || cJSON_GetArraySize(v) > CFG_MAX_RULES) {
            snprintf(err, el, "track must be an array of at most %d rules", CFG_MAX_RULES);
            return false;
        }
        int n = 0;
        const cJSON *r;
        cJSON_ArrayForEach(r, v) {
            if (!parse_rule(r, &c->rules[n], err, el))
                return false;
            n++;
        }
        c->nrules = (uint8_t)n;
    }
    return true;
}

static char *to_json(const node_cfg_t *c, bool mask)
{
    cJSON *j = cJSON_CreateObject();
    if (!j)
        return NULL;
    cJSON_AddNumberToObject(j, "version", c->version);
    cJSON_AddStringToObject(j, "name", c->name);
    cJSON *m = cJSON_AddObjectToObject(j, "mqtt");
    cJSON_AddStringToObject(m, "uri", c->mqtt_uri);
    cJSON_AddStringToObject(m, "user", c->mqtt_user);
    cJSON_AddStringToObject(m, "pass", mask ? (c->mqtt_pass[0] ? "***" : "") : c->mqtt_pass);
    cJSON_AddStringToObject(j, "ntp", c->ntp);
    const power_cfg_t *p = &c->power;
    cJSON *pw = cJSON_AddObjectToObject(j, "power");
    cJSON *pb = cJSON_AddObjectToObject(pw, "batt");
    cJSON_AddNumberToObject(pb, "pin", p->batt_pin);
    cJSON_AddNumberToObject(pb, "ratio", p->batt_ratio);
    cJSON *pp = cJSON_AddObjectToObject(pw, "panel");
    cJSON_AddNumberToObject(pp, "pin", p->panel_pin);
    cJSON_AddNumberToObject(pp, "ratio", p->panel_ratio);
    cJSON_AddNumberToObject(pp, "dark_v", p->dark_v);
    cJSON_AddNumberToObject(pp, "light_v", p->light_v);
    cJSON_AddBoolToObject(pw, "sleep", p->sleep);
    cJSON_AddNumberToObject(pw, "low_v", p->low_v);
    cJSON_AddNumberToObject(pw, "ok_v", p->ok_v);
    cJSON_AddNumberToObject(pw, "crit_v", p->crit_v);
    cJSON_AddNumberToObject(pw, "night_wake_min", p->night_wake_min);
    cJSON_AddNumberToObject(pw, "survival_wake_min", p->survival_wake_min);
    cJSON_AddNumberToObject(pw, "awake_s", p->awake_s);
    cJSON_AddBoolToObject(pw, "eco", p->eco);
    cJSON_AddNumberToObject(pw, "eco_wake_min", p->eco_wake_min);
    cJSON_AddNumberToObject(pw, "eco_full_v", p->eco_full_v);
    cJSON_AddNumberToObject(pw, "eco_full_panel_v", p->eco_full_panel_v);
    cJSON_AddNumberToObject(j, "batch_ms", c->batch_ms);
    cJSON_AddNumberToObject(j, "census_s", c->census_s);
    cJSON_AddNumberToObject(j, "census_max", c->census_max);
    cJSON_AddNumberToObject(j, "telemetry_s", c->telemetry_s);
    cJSON *s = cJSON_AddObjectToObject(j, "scan");
    cJSON_AddNumberToObject(s, "interval_ms", c->scan_interval_ms);
    cJSON_AddNumberToObject(s, "window_ms", c->scan_window_ms);
    cJSON *t = cJSON_AddArrayToObject(j, "track");
    for (int i = 0; i < c->nrules; i++)
        cJSON_AddItemToArray(t, rule_to_json(&c->rules[i]));
    char *out = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    return out;
}

char *cfg_to_json(bool mask)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
    char *out = to_json(&s_cfg, mask);
    xSemaphoreGive(s_lock);
    return out;
}

// Store c in NVS. On failure err says why and nothing in RAM has changed.
static esp_err_t save(const node_cfg_t *c, char *err, size_t el)
{
    char *json = to_json(c, false);
    if (!json) {
        snprintf(err, el, "out of memory");
        return ESP_ERR_NO_MEM;
    }
    esp_err_t e;
    size_t n = strlen(json);
    if (n >= CFG_JSON_MAX) {
        snprintf(err, el, "config too large to store: %u bytes as JSON, max %d", (unsigned)n, CFG_JSON_MAX - 1);
        e = ESP_ERR_INVALID_SIZE;
    } else {
        nvs_handle_t h;
        e = nvs_open("cfg", NVS_READWRITE, &h);
        if (e == ESP_OK) {
            e = nvs_set_str(h, "json", json);
            if (e == ESP_OK)
                e = nvs_commit(h);
            nvs_close(h);
        }
        if (e != ESP_OK) {
            ESP_LOGE(TAG, "failed to save config: %s", esp_err_to_name(e));
            snprintf(err, el, "could not save the config (%s)", esp_err_to_name(e));
        }
    }
    cJSON_free(json);
    return e;
}

esp_err_t cfg_apply_json(const char *json, bool remote, bool *changed_mqtt, char *err, size_t el)
{
    if (changed_mqtt)
        *changed_mqtt = false;
    cJSON *j = cJSON_Parse(json);
    if (!j) {
        snprintf(err, el, "invalid JSON");
        return ESP_ERR_INVALID_ARG;
    }
    node_cfg_t *tmp = malloc(sizeof *tmp);
    if (!tmp) {
        cJSON_Delete(j);
        snprintf(err, el, "out of memory");
        return ESP_ERR_NO_MEM;
    }
    esp_err_t ret = ESP_OK;
    bool mq = false;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    *tmp = s_cfg;
    bool unchanged = false;
    if (!apply(tmp, j, remote ? SRC_REMOTE : SRC_LOCAL, err, el)) {
        ret = ESP_ERR_INVALID_ARG;
    } else {
        unchanged = memcmp(tmp, &s_cfg, sizeof *tmp) == 0;
        // Only a config that made it into flash takes effect, so RAM and NVS never disagree.
        if (!unchanged)
            ret = save(tmp, err, el);
        if (ret == ESP_OK) {
            mq = strcmp(tmp->mqtt_uri, s_cfg.mqtt_uri) || strcmp(tmp->mqtt_user, s_cfg.mqtt_user) ||
                 strcmp(tmp->mqtt_pass, s_cfg.mqtt_pass) || strcmp(tmp->name, s_cfg.name);
            if (!unchanged) {
                s_cfg = *tmp;
                s_gen++;
            }
            ESP_LOGI(TAG, "config v%lu applied%s: %u track rule(s), batch %u ms, census %u s",
                     (unsigned long)s_cfg.version, unchanged ? " (no change)" : "", s_cfg.nrules, s_cfg.batch_ms,
                     s_cfg.census_s);
        }
    }
    xSemaphoreGive(s_lock);
    cJSON_Delete(j);
    free(tmp);
    if (ret != ESP_OK) {
        ESP_LOGW(TAG, "config rejected: %s", err);
        return ret;
    }
    if (changed_mqtt)
        *changed_mqtt = mq;
    ble_scan_apply_cfg();
    power_apply_cfg();
    return ESP_OK;
}

esp_err_t cfg_init(void)
{
    s_lock = xSemaphoreCreateMutex();
    set_defaults(&s_cfg);
    nvs_handle_t h;
    if (nvs_open("cfg", NVS_READONLY, &h) != ESP_OK)
        return ESP_OK;
    size_t len = 0;
    if (nvs_get_str(h, "json", NULL, &len) == ESP_OK && len > 1) {
        char *json = malloc(len);
        if (json && nvs_get_str(h, "json", json, &len) == ESP_OK) {
            cJSON *j = cJSON_Parse(json);
            char err[96];
            if (!j || !apply(&s_cfg, j, SRC_STORED, err, sizeof err)) {
                ESP_LOGE(TAG, "stored config invalid, using defaults");
                set_defaults(&s_cfg);
            }
            cJSON_Delete(j);
        }
        free(json);
    }
    nvs_close(h);
    char uri[128];
    util_redact_url(uri, sizeof uri, s_cfg.mqtt_uri);
    ESP_LOGI(TAG, "loaded config v%lu: mqtt %s, %u track rule(s)", (unsigned long)s_cfg.version,
             uri[0] ? uri : "(not set)", s_cfg.nrules);
    return ESP_OK;
}
