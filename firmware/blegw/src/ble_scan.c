// Passive BLE observer (NimBLE).
//
// Keeps a table of recently heard devices (RSSI stats, last payload) and feeds two reporting tiers:
//   - track:  adverts matching the configured track rules go into a queue that mqtt_link drains
//             into batches (report "all" = every advert, "changes" = only when the payload changes)
//   - census: a periodic per-device summary of everything heard since the last census

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "host/ble_hs.h"
#include "host/util/util.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "config.h"
#include "node.h"
#include "blegw_util.h"

static const char *TAG = "ble";

#define MAX_DEVICES   BLE_MAX_DEVICES
#define TRACK_QUEUE   96
#define RULE_UNKNOWN  (-2)   // needs (re)evaluation
#define RULE_NONE     (-1)

typedef struct {
    uint8_t addr[6];        // NimBLE order (little-endian: addr[5] is the first byte printed)
    uint8_t addr_type;
    uint8_t adv_type;       // last event type (0 ADV_IND, 2 SCAN_IND, 3 NONCONN_IND, 4 SCAN_RSP ...)
    int8_t rssi;            // last
    int8_t rssi_max;
    int16_t rssi_avg_x16;   // exponential moving average, fixed point x16
    int8_t rule;            // index of the matching track rule, RULE_NONE or RULE_UNKNOWN
    uint32_t count;
    int64_t first_us, last_us;
    uint32_t hash;          // FNV-1a of the current payload
    uint32_t trk_hash;      // payload hash last sent on the track tier
    // census window
    uint32_t c_count0;      // count at the last census
    int8_t c_rmin, c_rmax;
    uint32_t c_hash;        // payload hash last sent in a census
    uint8_t adv_len;
    uint8_t adv[BLE_ADV_MAX];
    char name[DEV_NAME_LEN + 1];
} dev_entry_t;

static dev_entry_t *s_devs;
static uint16_t s_ndevs;
static SemaphoreHandle_t s_lock;
static QueueHandle_t s_track_q;
static track_rule_t s_rules[CFG_MAX_RULES];
static uint8_t s_nrules;
static uint16_t s_itvl_ms = 50, s_window_ms = 30;
static uint8_t s_own_addr_type;
static volatile bool s_running, s_synced, s_paused;   // paused: a GATT session is connecting
static uint32_t s_adv_total, s_adv_last_total, s_adv_per_s, s_restarts, s_track_queued, s_track_dropped;
static esp_timer_handle_t s_rate_timer;

static int gap_event(struct ble_gap_event *ev, void *arg);

static void rate_cb(void *arg)
{
    uint32_t t = s_adv_total;
    s_adv_per_s = t - s_adv_last_total;
    s_adv_last_total = t;
}

static uint32_t fnv1a(const uint8_t *d, int n)
{
    uint32_t h = 2166136261u;
    for (int i = 0; i < n; i++)
        h = (h ^ d[i]) * 16777619u;
    return h;
}

// Pull the local name (AD types 0x09 complete / 0x08 short) out of an advert, if present.
static void extract_name(const uint8_t *d, uint8_t len, char *out)
{
    for (int i = 0; i + 1 < len;) {
        uint8_t l = d[i];
        if (l == 0 || i + 1 + l > len)
            break;
        uint8_t type = d[i + 1];
        if (type == 0x09 || type == 0x08) {
            int n = l - 1 > DEV_NAME_LEN ? DEV_NAME_LEN : l - 1;
            for (int k = 0; k < n; k++) {
                char c = (char)d[i + 2 + k];
                out[k] = (c < 0x20 || c > 0x7e || c == '"' || c == '\\') ? '?' : c;
            }
            out[n] = 0;
            return;
        }
        i += 1 + l;
    }
}

// ---- track rule matching -------------------------------------------------------------

static bool ad_has_uuid(const uint8_t *d, int len, const uint8_t *uuid, int ulen)
{
    for (int i = 0; i + 1 < len;) {
        int l = d[i];
        if (l == 0 || i + 1 + l > len)
            break;
        uint8_t t = d[i + 1];
        bool list16 = (t == 0x02 || t == 0x03), list128 = (t == 0x06 || t == 0x07);
        if ((ulen == 2 && list16) || (ulen == 16 && list128))
            for (int k = i + 2; k + ulen <= i + 1 + l; k += ulen)
                if (memcmp(d + k, uuid, ulen) == 0)
                    return true;
        i += 1 + l;
    }
    return false;
}

static bool ad_match_svc_data(const uint8_t *d, int len, const track_rule_t *r)
{
    for (int i = 0; i + 1 < len;) {
        int l = d[i];
        if (l == 0 || i + 1 + l > len)
            break;
        if (d[i + 1] == 0x16 && l >= 3 && (d[i + 2] | d[i + 3] << 8) == r->svc_data_uuid) {
            const uint8_t *sd = d + i + 4;   // service data after the UUID
            int sl = l - 3;
            if (!r->match_len)
                return true;
            if (r->match_off + r->match_len <= sl && memcmp(sd + r->match_off, r->match, r->match_len) == 0)
                return true;
        }
        i += 1 + l;
    }
    return false;
}

static bool ad_match_mfg(const uint8_t *d, int len, uint16_t id)
{
    for (int i = 0; i + 1 < len;) {
        int l = d[i];
        if (l == 0 || i + 1 + l > len)
            break;
        if (d[i + 1] == 0xFF && l >= 3 && (d[i + 2] | d[i + 3] << 8) == id)
            return true;
        i += 1 + l;
    }
    return false;
}

static bool rule_matches(const track_rule_t *r, const dev_entry_t *e)
{
    if (r->has_addr)
        for (int k = 0; k < 6; k++)
            if (r->addr[k] != e->addr[5 - k])
                return false;
    if (r->name[0]) {
        size_t n = strlen(r->name);
        bool prefix = r->name[n - 1] == '*';
        if (prefix ? strncmp(e->name, r->name, n - 1) != 0 : strcmp(e->name, r->name) != 0)
            return false;
    }
    if (r->uuid_len && !ad_has_uuid(e->adv, e->adv_len, r->uuid, r->uuid_len))
        return false;
    if (r->has_svc_data && !ad_match_svc_data(e->adv, e->adv_len, r))
        return false;
    if (r->has_mfg && !ad_match_mfg(e->adv, e->adv_len, r->mfg_id))
        return false;
    return true;
}

static int8_t find_rule(const dev_entry_t *e)
{
    for (int i = 0; i < s_nrules; i++)
        if (rule_matches(&s_rules[i], e))
            return (int8_t)i;
    return RULE_NONE;
}

// ---- advert handling -----------------------------------------------------------------

static void record(const struct ble_gap_disc_desc *d)
{
    int64_t now = esp_timer_get_time();
    s_adv_total++;
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(5)) != pdTRUE)
        return;
    dev_entry_t *e = NULL;
    for (int i = 0; i < s_ndevs; i++) {
        if (s_devs[i].addr_type == d->addr.type && memcmp(s_devs[i].addr, d->addr.val, 6) == 0) {
            e = &s_devs[i];
            break;
        }
    }
    if (!e) {
        if (s_ndevs < MAX_DEVICES) {
            e = &s_devs[s_ndevs++];
        } else {                              // evict the least recently heard
            e = &s_devs[0];
            for (int i = 1; i < s_ndevs; i++)
                if (s_devs[i].last_us < e->last_us)
                    e = &s_devs[i];
        }
        memset(e, 0, sizeof *e);
        memcpy(e->addr, d->addr.val, 6);
        e->addr_type = d->addr.type;
        e->first_us = now;
        e->rssi_max = -127;
        e->rssi_avg_x16 = d->rssi * 16;
        e->rule = RULE_UNKNOWN;
        e->c_rmin = 127;
        e->c_rmax = -127;
    }
    e->count++;
    e->last_us = now;
    e->rssi = d->rssi;
    if (d->rssi > e->rssi_max)
        e->rssi_max = d->rssi;
    if (d->rssi < e->c_rmin)
        e->c_rmin = d->rssi;
    if (d->rssi > e->c_rmax)
        e->c_rmax = d->rssi;
    e->rssi_avg_x16 += (d->rssi * 16 - e->rssi_avg_x16) / 8;
    e->adv_type = d->event_type;
    // Keep the advertising payload, but don't let an empty scan response overwrite it.
    if (d->event_type != BLE_HCI_ADV_RPT_EVTYPE_SCAN_RSP || d->length_data > 0) {
        uint8_t n = d->length_data > BLE_ADV_MAX ? BLE_ADV_MAX : d->length_data;
        uint32_t h = fnv1a(d->data, n);
        if (h != e->hash || n != e->adv_len) {
            memcpy(e->adv, d->data, n);
            e->adv_len = n;
            e->hash = h;
            extract_name(d->data, n, e->name);
            e->rule = RULE_UNKNOWN;
        }
    }

    // Track tier
    if (e->rule == RULE_UNKNOWN)
        e->rule = find_rule(e);
    if (e->rule >= 0 && d->rssi >= s_rules[e->rule].min_rssi) {
        bool changed = e->hash != e->trk_hash;
        if (s_rules[e->rule].report == REPORT_ALL || changed) {
            track_sample_t s = {.addr_type = e->addr_type, .rssi = d->rssi, .t_us = now, .hash = e->hash};
            for (int k = 0; k < 6; k++)
                s.addr[k] = e->addr[5 - k];
            if (changed) {
                s.plen = e->adv_len;
                memcpy(s.p, e->adv, e->adv_len);
            }
            if (xQueueSend(s_track_q, &s, 0) == pdTRUE) {
                s_track_queued++;
                if (changed)
                    e->trk_hash = e->hash;
            } else {
                s_track_dropped++;
            }
        }
    }
    xSemaphoreGive(s_lock);
}

static void start_scan(void)
{
    if (s_paused || s_running)
        return;
    struct ble_gap_disc_params p = {
        .itvl = (uint16_t)(s_itvl_ms * 1000 / 625),
        .window = (uint16_t)(s_window_ms * 1000 / 625),
        .filter_policy = 0,
        .limited = 0,
        .passive = 1,
        .filter_duplicates = 0,   // we want every advert: rate and RSSI matter
    };
    int rc = ble_gap_disc(s_own_addr_type, BLE_HS_FOREVER, &p, gap_event, NULL);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_gap_disc failed: %d", rc);
        s_running = false;
        return;
    }
    s_running = true;
    ESP_LOGI(TAG, "passive scan running (interval %u ms, window %u ms)", s_itvl_ms, s_window_ms);
}

static int gap_event(struct ble_gap_event *ev, void *arg)
{
    switch (ev->type) {
    case BLE_GAP_EVENT_DISC:
        record(&ev->disc);
        return 0;
    case BLE_GAP_EVENT_DISC_COMPLETE:
        s_running = false;
        if (s_paused)
            return 0;
        ESP_LOGW(TAG, "scan ended (reason %d), restarting", ev->disc_complete.reason);
        s_restarts++;
        start_scan();
        return 0;
    default:
        return 0;
    }
}

static void on_sync(void)
{
    ble_hs_util_ensure_addr(0);
    ble_hs_id_infer_auto(0, &s_own_addr_type);
    s_synced = true;
    start_scan();
}

static void on_reset(int reason)
{
    s_running = false;
    ESP_LOGE(TAG, "NimBLE host reset, reason %d", reason);
}

static void host_task(void *param)
{
    nimble_port_run();               // returns only when nimble_port_stop() is called
    nimble_port_freertos_deinit();
}

void ble_scan_resync(void)
{
    if (!s_lock)
        return;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    for (int i = 0; i < s_ndevs; i++) {
        s_devs[i].trk_hash = 0;          // next track sample carries the payload again
        s_devs[i].c_hash = 0;            // and so does the next census entry
    }
    xSemaphoreGive(s_lock);
}

void ble_scan_apply_cfg(void)
{
    if (!s_lock)
        return;
    node_cfg_t *c = malloc(sizeof *c);     // too big for the callers' stacks
    if (!c) {
        ESP_LOGE(TAG, "out of memory: config change not applied to the scanner");
        return;
    }
    cfg_snapshot(c);
    xSemaphoreTake(s_lock, portMAX_DELAY);
    memcpy(s_rules, c->rules, sizeof s_rules);
    s_nrules = c->nrules;
    for (int i = 0; i < s_ndevs; i++) {
        s_devs[i].rule = RULE_UNKNOWN;
        s_devs[i].trk_hash = 0;          // resend payloads under the new rules
    }
    bool rescan = c->scan_interval_ms != s_itvl_ms || c->scan_window_ms != s_window_ms;
    s_itvl_ms = c->scan_interval_ms;
    s_window_ms = c->scan_window_ms;
    xSemaphoreGive(s_lock);
    free(c);
    if (rescan && s_synced && !s_paused) {
        ble_gap_disc_cancel();           // no DISC_COMPLETE event follows a cancel
        s_running = false;
        start_scan();
    }
}

// True once the table, its lock and the track queue exist (ble_scan_start got that far).
static bool tables_ready(void) { return s_devs && s_lock && s_track_q; }

esp_err_t ble_scan_start(void)
{
    s_devs = calloc(MAX_DEVICES, sizeof *s_devs);
    s_track_q = xQueueCreate(TRACK_QUEUE, sizeof(track_sample_t));
    if (s_devs && s_track_q)
        s_lock = xSemaphoreCreateMutex();      // created last: the other functions test it first
    if (!tables_ready())
        return ESP_ERR_NO_MEM;
    ble_scan_apply_cfg();

    esp_err_t err = nimble_port_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "nimble_port_init: %s", esp_err_to_name(err));
        return err;
    }
    ble_hs_cfg.sync_cb = on_sync;
    ble_hs_cfg.reset_cb = on_reset;
    nimble_port_freertos_init(host_task);

    const esp_timer_create_args_t a = {.callback = rate_cb, .name = "ble_rate"};
    esp_timer_create(&a, &s_rate_timer);
    esp_timer_start_periodic(s_rate_timer, 1000000);
    return ESP_OK;
}

// ---- GATT sessions (gatt.c) ------------------------------------------------------------
// NimBLE can't start a connection while it is scanning, so a session pauses the scan while it
// connects and resumes it as soon as the link is up (scanning while connected is fine).

bool ble_scan_ready(void) { return s_synced; }

uint8_t ble_scan_own_addr_type(void) { return s_own_addr_type; }

void ble_scan_pause(void)
{
    s_paused = true;
    if (s_running) {
        ble_gap_disc_cancel();
        s_running = false;
    }
}

void ble_scan_resume(void)
{
    s_paused = false;
    if (s_synced && !s_running)
        start_scan();
}

int32_t ble_scan_age_ms(const uint8_t addr[6])
{
    int32_t age = -1;
    if (!s_lock)
        return -1;
    int64_t now = esp_timer_get_time();
    xSemaphoreTake(s_lock, portMAX_DELAY);
    for (int i = 0; i < s_ndevs; i++) {
        bool same = true;
        for (int k = 0; k < 6 && same; k++)
            same = s_devs[i].addr[5 - k] == addr[k];
        if (same) {
            int32_t a = (int32_t)((now - s_devs[i].last_us) / 1000);
            if (age < 0 || a < age)
                age = a;
        }
    }
    xSemaphoreGive(s_lock);
    return age;
}

void ble_scan_get_stats(ble_stats_t *out)
{
    out->running = s_running;
    out->adv_total = s_adv_total;
    out->adv_per_s = s_adv_per_s;
    out->devices = s_ndevs;
    out->capacity = MAX_DEVICES;
    out->restarts = s_restarts;
    out->track_rules = s_nrules;
    out->track_queued = s_track_queued;
    out->track_dropped = s_track_dropped;
}

int ble_scan_track_drain(track_sample_t *out, int max, uint32_t wait_ms)
{
    int n = 0;
    if (!s_track_q) {
        if (wait_ms)
            vTaskDelay(pdMS_TO_TICKS(wait_ms));
        return 0;
    }
    if (max > 0 && xQueueReceive(s_track_q, &out[0], pdMS_TO_TICKS(wait_ms)) == pdTRUE)
        n = 1;
    while (n > 0 && n < max && xQueueReceive(s_track_q, &out[n], 0) == pdTRUE)
        n++;
    return n;
}

static int cmp_rssi_desc(const void *a, const void *b)
{
    return ((const census_entry_t *)b)->rssi - ((const census_entry_t *)a)->rssi;
}

int ble_scan_census(census_entry_t **out, int max)
{
    *out = NULL;
    if (!tables_ready())
        return 0;
    // Size the list for what was heard, not for a full table: heap is short, above all on a C3.
    int cap = 0;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    for (int i = 0; i < s_ndevs; i++)
        cap += s_devs[i].count != s_devs[i].c_count0;
    xSemaphoreGive(s_lock);
    if (!cap)
        return 0;
    census_entry_t *all = malloc(cap * sizeof *all);
    if (!all)
        return -1;
    int64_t now = esp_timer_get_time();
    int n = 0;
    xSemaphoreTake(s_lock, portMAX_DELAY);
    for (int i = 0; i < s_ndevs && n < cap; i++) {    // one first heard just now can wait for the next census
        dev_entry_t *e = &s_devs[i];
        uint32_t heard = e->count - e->c_count0;
        if (!heard)
            continue;
        census_entry_t *c = &all[n++];
        memset(c, 0, sizeof *c);
        c->idx = (uint16_t)i;
        for (int k = 0; k < 6; k++)
            c->addr[k] = e->addr[5 - k];
        c->addr_type = e->addr_type;
        c->adv_type = e->adv_type;
        c->rssi = e->rssi;
        c->rmin = e->c_rmin;
        c->rmax = e->c_rmax;
        c->n = heard;
        c->age_ms = (uint32_t)((now - e->last_us) / 1000);
        c->tracked = e->rule >= 0;
        strlcpy(c->name, e->name, sizeof c->name);
        c->hash = e->hash;
        if (e->hash != e->c_hash) {      // payload only when it changed since the last census
            c->plen = e->adv_len;
            memcpy(c->p, e->adv, e->adv_len);
        }
    }
    xSemaphoreGive(s_lock);
    qsort(all, n, sizeof *all, cmp_rssi_desc);
    if (n > max)
        n = max;
    // Close the window only for the entries we report; the rest keep accumulating.
    xSemaphoreTake(s_lock, portMAX_DELAY);
    for (int k = 0; k < n; k++) {
        if (all[k].idx >= s_ndevs)
            continue;
        dev_entry_t *e = &s_devs[all[k].idx];
        bool same = e->addr_type == all[k].addr_type;   // the slot may have been reused meanwhile
        for (int b = 0; b < 6 && same; b++)
            same = e->addr[5 - b] == all[k].addr[b];
        if (!same)
            continue;
        e->c_count0 = e->count;
        e->c_rmin = 127;
        e->c_rmax = -127;
        if (all[k].plen)
            e->c_hash = all[k].hash;
    }
    xSemaphoreGive(s_lock);
    *out = all;
    return n;
}

const char *ble_addr_type_str(uint8_t t)
{
    switch (t) {
    case BLE_ADDR_PUBLIC:    return "public";
    case BLE_ADDR_RANDOM:    return "random";
    case BLE_ADDR_PUBLIC_ID: return "public_id";
    case BLE_ADDR_RANDOM_ID: return "random_id";
    default:                 return "?";
    }
}

esp_err_t ble_scan_send_devices_json(httpd_req_t *req, uint32_t max_age_s)
{
    if (!tables_ready())
        return web_send_error(req, "503 Service Unavailable", "Bluetooth did not start");
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    char line[440];
    bool first = true;
    httpd_resp_send_chunk(req, "[", 1);
    // Copy one entry at a time: the scanner isn't blocked while the response trickles out, and a full
    // copy of the table (15 KB) wouldn't fit in a C3's heap. Entries stay in their slots.
    for (int i = 0;; i++) {
        dev_entry_t copy, *e = &copy;
        xSemaphoreTake(s_lock, portMAX_DELAY);
        bool more = i < s_ndevs;
        if (more)
            copy = s_devs[i];
        xSemaphoreGive(s_lock);
        if (!more)
            break;
        uint32_t age_ms = (uint32_t)((esp_timer_get_time() - e->last_us) / 1000);
        if (max_age_s && age_ms > max_age_s * 1000)
            continue;
        char hex[BLE_ADV_MAX * 2 + 1], mac[18];
        util_hex(hex, e->adv, e->adv_len);
        const uint8_t printed[6] = {e->addr[5], e->addr[4], e->addr[3], e->addr[2], e->addr[1], e->addr[0]};
        util_fmt_mac(mac, printed);
        int len = snprintf(line, sizeof line,
                           "%s{\"mac\":\"%s\",\"addr_type\":\"%s\",\"name\":\"%s\","
                           "\"rssi\":%d,\"rssi_avg\":%.1f,\"rssi_max\":%d,\"count\":%lu,\"age_ms\":%lu,"
                           "\"seen_s\":%lu,\"adv_type\":%u,\"tracked\":%s,\"adv\":\"%s\"}",
                           first ? "" : ",", mac, ble_addr_type_str(e->addr_type), e->name, e->rssi, e->rssi_avg_x16 / 16.0,
                           e->rssi_max, (unsigned long)e->count, (unsigned long)age_ms,
                           (unsigned long)((e->last_us - e->first_us) / 1000000), e->adv_type,
                           e->rule >= 0 ? "true" : "false", hex);
        first = false;
        if (httpd_resp_send_chunk(req, line, len) != ESP_OK)
            break;
    }
    httpd_resp_send_chunk(req, "]", 1);
    return httpd_resp_send_chunk(req, NULL, 0);
}
