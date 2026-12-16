// MQTT link to the server. Topics, all under blegw/v1/{node_id}/:
//
//   status        node->srv  retained  {"state":"online",...}; last will {"state":"offline"};
//                                      {"state":"sleeping","until":ms,...} before a deep sleep (power.c)
//   telemetry     node->srv            every telemetry_s
//   adv           node->srv            track-tier batches every batch_ms
//   census        node->srv            every census_s (split into parts)
//   config        srv->node  retained  desired config (track rules, timing); applied + saved
//   cmd           srv->node            {"id":"..","op":"reboot|ota|census|resync|get_config|stay_awake","args":{..}}
//   cmd/result    node->srv            {"id":"..","ok":true|false,...}; also reports a rejected config
//                                      and incoming messages that were too large or had to be dropped
//   gatt/req      srv->node            scripted GATT session request (gatt.c)
//   gatt/evt      node->srv            its result
//
// The broker address/credentials are local config (set when the server adopts the node, or with
// PUT /api/v1/config), never taken from MQTT itself. The client id is the node id, which the broker
// requires to match the node's account; the broker's ACLs limit each node to its own topics.
//
// Threading: the MQTT event handler only records state, subscribes, and copies incoming messages
// into a queue. The reporter task handles them and does all publishing, except the GATT result
// (GATT task) and the sleep notice (power task). The client handle is guarded by s_mx, which the
// event handler never takes: esp-mqtt holds its own lock while it dispatches events, so a task that
// held s_mx while waiting for that lock would deadlock against a handler waiting for s_mx.

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "cJSON.h"
#include "esp_app_desc.h"
#include "esp_attr.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "mqtt_client.h"
#include "config.h"
#include "node.h"
#include "blegw_util.h"

static const char *TAG = "mqtt";

#define TRACK_BATCH_MAX  48
#define MSG_BUF          8192
#define CENSUS_PER_MSG   25
#define RX_MAX           8192          // largest incoming message, including the terminator
#define RX_QUEUE         6

typedef enum { RX_WAKE = 0, RX_CONFIG, RX_CMD, RX_GATT, RX_OVERSIZE } rx_kind_t;

typedef struct {
    rx_kind_t kind;
    rx_kind_t topic;                   // RX_OVERSIZE: which topic it came in on
    int len;
    char *data;                        // malloc'd, NUL-terminated; owned by the queue's receiver
} rx_msg_t;

static esp_mqtt_client_handle_t s_client;   // guarded by s_mx
static SemaphoreHandle_t s_mx;
static QueueHandle_t s_rxq;
static TaskHandle_t s_task;
static volatile bool s_connected, s_restart, s_census_now, s_status_now, s_sleeping;
static volatile const char *s_state = "off";
static int64_t s_conn_at_us;
static uint32_t s_connects, s_published, s_failed;
static volatile uint32_t s_rx_dropped;
RTC_DATA_ATTR static uint32_t s_seq;   // carries on across deep sleep, so the server sees no gap
static volatile int s_acked;           // msg id of the last QoS 1 publish the broker acknowledged
static char s_err[64];
static char s_base[48];                // "blegw/v1/blegw-a1b2c3"
static node_cfg_t *s_cfg;              // the reporter's copy of the config (cfg_refresh)
static uint32_t s_cfg_gen;
static bool s_cfg_valid;

// ---- helpers -----------------------------------------------------------------------

static void topic(char *buf, size_t len, const char *suffix)
{
    snprintf(buf, len, "%s/%s", s_base, suffix);
}

static const char *topic_name(rx_kind_t k)
{
    switch (k) {
    case RX_CONFIG: return "config";
    case RX_CMD:    return "cmd";
    case RX_GATT:   return "gatt/req";
    default:        return "?";
    }
}

// Reporter task only: bring s_cfg up to date with the live config.
static void cfg_refresh(void)
{
    uint32_t g = cfg_generation();
    if (!s_cfg_valid || s_cfg_gen != g) {
        cfg_snapshot(s_cfg);
        s_cfg_gen = g;
        s_cfg_valid = true;
    }
}

static bool publish(const char *suffix, const char *data, int len, int qos, bool retain)
{
    if (!s_mx)
        return false;
    char t[96];
    topic(t, sizeof t, suffix);
    bool ok = false;
    xSemaphoreTake(s_mx, portMAX_DELAY);
    if (s_client && s_connected && !s_sleeping) {
        ok = esp_mqtt_client_publish(s_client, t, data, len, qos, retain) >= 0;
        if (ok)
            s_published++;
        else
            s_failed++;
    }
    xSemaphoreGive(s_mx);
    return ok;
}

static int64_t epoch_of(int64_t t_us)
{
    int64_t now_ms = node_epoch_ms();
    return now_ms ? now_ms - (esp_timer_get_time() - t_us) / 1000 : 0;
}

static void publish_status(void)
{
    cfg_refresh();
    wifi_info_t w;
    wifi_mgr_get_info(&w);
    char pw[200], api[48];
    power_json(pw, sizeof pw);
    snprintf(api, sizeof api, "http://%s/api/v1", w.ip);
    cJSON *j = cJSON_CreateObject();
    if (!j)
        return;
    cJSON_AddStringToObject(j, "state", "online");
    cJSON_AddStringToObject(j, "fw", esp_app_get_description()->version);
    cJSON_AddStringToObject(j, "ip", w.ip);
    cJSON_AddStringToObject(j, "name", s_cfg->name);
    cJSON_AddNumberToObject(j, "cfg", s_cfg->version);
    cJSON_AddNumberToObject(j, "sessions", gatt_active() ? 1 : 0);
    cJSON_AddNumberToObject(j, "gatt", 1);
    cJSON_AddStringToObject(j, "boot", node_reset_reason_str());
    cJSON_AddStringToObject(j, "api", api);
    cJSON_AddRawToObject(j, "power", pw);
    char *s = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    if (s)
        publish("status", s, (int)strlen(s), 1, true);
    cJSON_free(s);
}

static void publish_telemetry(void)
{
    cfg_refresh();
    wifi_info_t w;
    ble_stats_t b;
    gatt_stats_t g;
    wifi_mgr_get_info(&w);
    ble_scan_get_stats(&b);
    gatt_get_stats(&g);
    const node_cfg_t *c = s_cfg;
    char buf[840], pw[200];
    power_json(pw, sizeof pw);
    int n = snprintf(buf, sizeof buf,
                     "{\"t\":%lld,\"uptime_s\":%lld,\"heap\":%lu,\"heap_min\":%lu,\"wifi_rssi\":%d,\"wifi_drops\":%lu,"
                     "\"adv_total\":%lu,\"adv_per_s\":%lu,\"devices\":%u,\"track_rules\":%u,\"track_queued\":%lu,"
                     "\"track_dropped\":%lu,\"published\":%lu,\"publish_failed\":%lu,\"mqtt_connects\":%lu,"
                     "\"scan\":{\"interval_ms\":%u,\"window_ms\":%u},\"gatt\":{\"sessions\":%lu,\"ok\":%lu,\"failed\":%lu,"
                     "\"rejected\":%lu},\"power\":%s,\"cfg\":%lu,\"fw\":\"%s\"}",
                     node_epoch_ms(), esp_timer_get_time() / 1000000, (unsigned long)esp_get_free_heap_size(),
                     (unsigned long)esp_get_minimum_free_heap_size(), w.rssi, (unsigned long)w.disconnects,
                     (unsigned long)b.adv_total, (unsigned long)b.adv_per_s, b.devices, b.track_rules,
                     (unsigned long)b.track_queued, (unsigned long)b.track_dropped, (unsigned long)s_published,
                     (unsigned long)s_failed, (unsigned long)s_connects, c->scan_interval_ms, c->scan_window_ms,
                     (unsigned long)g.sessions, (unsigned long)g.ok, (unsigned long)g.failed,
                     (unsigned long)g.rejected, pw, (unsigned long)c->version, esp_app_get_description()->version);
    if (n > 0 && n < (int)sizeof buf)
        publish("telemetry", buf, n, 0, false);
}

// ---- track tier ----------------------------------------------------------------------

static void publish_track(char *buf, track_sample_t *s, int n)
{
    if (!s_connected)
        return;                     // no offline buffering: drop while disconnected
    int64_t t0_us = s[0].t_us;
    int64_t t0 = epoch_of(t0_us);
    size_t o = util_appendf(buf, MSG_BUF, 0, "{\"seq\":%lu,\"t0\":%lld,\"synced\":%s,\"gatt\":%s,\"s\":[",
                            (unsigned long)++s_seq, t0, node_time_synced() ? "true" : "false",
                            gatt_active() ? "true" : "false");
    for (int i = 0; i < n; i++) {
        if (o > MSG_BUF - 200) {    // full: send what we have, start another batch
            o = util_appendf(buf, MSG_BUF, o, "]}");
            publish("adv", buf, (int)o, 0, false);
            publish_track(buf, s + i, n - i);
            return;
        }
        char mac[18];
        util_fmt_mac(mac, s[i].addr);
        o = util_appendf(buf, MSG_BUF, o, "%s{\"a\":\"%s\",\"r\":%d,\"dt\":%lld", i ? "," : "", mac, s[i].rssi,
                         (s[i].t_us - t0_us) / 1000);
        if (s[i].plen) {
            char p[BLE_ADV_MAX * 2 + 1];
            util_hex(p, s[i].p, s[i].plen);
            o = util_appendf(buf, MSG_BUF, o, ",\"t\":\"%s\",\"h\":\"%08lx\",\"p\":\"%s\"",
                             ble_addr_type_str(s[i].addr_type), (unsigned long)s[i].hash, p);
        }
        o = util_appendf(buf, MSG_BUF, o, "}");
    }
    o = util_appendf(buf, MSG_BUF, o, "]}");
    publish("adv", buf, (int)o, 0, false);
}

// ---- census --------------------------------------------------------------------------

static void publish_census(char *buf)
{
    const node_cfg_t *c = s_cfg;
    int max = c->census_max < BLE_MAX_DEVICES ? c->census_max : BLE_MAX_DEVICES;
    census_entry_t *e;
    int n = ble_scan_census(&e, max);
    if (n < 0) {                    // don't report "nothing heard"; the next census covers this window too
        ESP_LOGW(TAG, "out of memory: census skipped");
        return;
    }
    int parts = n ? (n + CENSUS_PER_MSG - 1) / CENSUS_PER_MSG : 1;
    int64_t t = node_epoch_ms();
    for (int part = 0; part < parts; part++) {
        size_t o = util_appendf(buf, MSG_BUF, 0, "{\"t\":%lld,\"window_s\":%u,\"part\":%d,\"parts\":%d,\"d\":[", t,
                                c->census_s, part + 1, parts);
        for (int i = part * CENSUS_PER_MSG; i < n && i < (part + 1) * CENSUS_PER_MSG; i++) {
            census_entry_t *d = &e[i];
            char mac[18];
            util_fmt_mac(mac, d->addr);
            o = util_appendf(buf, MSG_BUF, o,
                             "%s{\"a\":\"%s\",\"t\":\"%s\",\"n\":%lu,\"r\":%d,\"rmin\":%d,\"rmax\":%d,\"age\":%lu,\"pdu\":%u",
                             i % CENSUS_PER_MSG ? "," : "", mac, ble_addr_type_str(d->addr_type), (unsigned long)d->n,
                             d->rssi, d->rmin, d->rmax, (unsigned long)d->age_ms, d->adv_type);
            if (d->name[0])             // ble_scan keeps only printable characters other than " and backslash
                o = util_appendf(buf, MSG_BUF, o, ",\"name\":\"%s\"", d->name);
            if (d->tracked)
                o = util_appendf(buf, MSG_BUF, o, ",\"trk\":true");
            if (d->plen) {
                char p[BLE_ADV_MAX * 2 + 1];
                util_hex(p, d->p, d->plen);
                o = util_appendf(buf, MSG_BUF, o, ",\"h\":\"%08lx\",\"p\":\"%s\"", (unsigned long)d->hash, p);
            }
            o = util_appendf(buf, MSG_BUF, o, "}");
        }
        o = util_appendf(buf, MSG_BUF, o, "]}");
        if (o >= MSG_BUF - 1)
            ESP_LOGW(TAG, "census part %d/%d too large, not sent", part + 1, parts);
        else
            publish("census", buf, (int)o, 0, false);
    }
    free(e);
}

// ---- incoming (reporter task) --------------------------------------------------------

static void cmd_result(const char *id, bool ok, const char *err, const char *extra_json)
{
    char *buf = malloc(MSG_BUF);
    if (!buf)
        return;
    char esc[128];
    util_json_escape(esc, sizeof esc, id);
    size_t n = util_appendf(buf, MSG_BUF, 0, "{\"id\":\"%s\",\"ok\":%s", esc, ok ? "true" : "false");
    if (err) {
        util_json_escape(esc, sizeof esc, err);
        n = util_appendf(buf, MSG_BUF, n, ",\"error\":\"%s\"", esc);
    }
    if (extra_json)
        n = util_appendf(buf, MSG_BUF, n, ",%s", extra_json);
    n = util_appendf(buf, MSG_BUF, n, "}");
    if (n >= MSG_BUF - 1) {                        // didn't fit: say so rather than send broken JSON
        util_json_escape(esc, sizeof esc, id);
        n = util_appendf(buf, MSG_BUF, 0, "{\"id\":\"%s\",\"ok\":false,\"error\":\"result too large\"}", esc);
    }
    publish("cmd/result", buf, (int)n, 1, false);
    free(buf);
}

static void handle_config(const char *data)
{
    char err[96];
    // The config topic can't change broker settings or the name (local-only keys), so there's no
    // reconnect to do here.
    if (cfg_apply_json(data, true, NULL, err, sizeof err) == ESP_OK)
        publish_status();           // carries the applied config version
    else
        cmd_result("config", false, err, "\"source\":\"config\"");
}

static void handle_cmd(const char *data)
{
    cJSON *j = cJSON_Parse(data);
    const cJSON *idj = cJSON_GetObjectItem(j, "id"), *opj = cJSON_GetObjectItem(j, "op");
    char id[40] = "?";
    if (cJSON_IsString(idj))
        strlcpy(id, idj->valuestring, sizeof id);
    const char *op = cJSON_IsString(opj) ? opj->valuestring : "";
    const cJSON *args = cJSON_GetObjectItem(j, "args");
    ESP_LOGI(TAG, "cmd %s: %s", id, op);

    if (strcmp(op, "reboot") == 0) {
        cmd_result(id, true, NULL, NULL);
        node_restart_later(1000);
    } else if (strcmp(op, "census") == 0) {
        s_census_now = true;
        cmd_result(id, true, NULL, NULL);
    } else if (strcmp(op, "resync") == 0) {
        ble_scan_resync();               // payloads again on the next adv batch and census
        s_census_now = true;
        cmd_result(id, true, NULL, NULL);
    } else if (strcmp(op, "get_config") == 0) {
        char *cfg = cfg_to_json(true);
        char *extra = cfg ? malloc(strlen(cfg) + 16) : NULL;
        if (extra)
            sprintf(extra, "\"config\":%s", cfg);
        cmd_result(id, extra != NULL, extra ? NULL : "out of memory", extra);
        free(extra);
        cJSON_free(cfg);
    } else if (strcmp(op, "stay_awake") == 0) {
        // Hold off deep sleep (power.c), e.g. to OTA a solar node at night. Only works while it's
        // awake, so send it when its status turns "online". args.minutes: 0 cancels, max 720, default 30.
        const cJSON *mj = cJSON_GetObjectItem(args, "minutes");
        int want = cJSON_IsNumber(mj) ? mj->valueint : 30;
        uint32_t granted = power_stay_awake(want > 0 ? (uint32_t)want : 0);
        char extra[32];
        snprintf(extra, sizeof extra, "\"minutes\":%lu", (unsigned long)granted);
        cmd_result(id, true, NULL, extra);
        publish_status();
    } else if (strcmp(op, "ota") == 0) {
        // args: {"url":"http://...","sha256":"<64 hex digits, optional>"}
        const cJSON *url = cJSON_GetObjectItem(args, "url"), *sha = cJSON_GetObjectItem(args, "sha256");
        if (!cJSON_IsString(url)) {
            cmd_result(id, false, "args.url missing", NULL);
        } else if (sha && !cJSON_IsString(sha)) {
            cmd_result(id, false, "args.sha256 must be a hex string", NULL);
        } else {
            esp_err_t err = ota_start_url(url->valuestring, sha ? sha->valuestring : NULL);
            cmd_result(id, err == ESP_OK,
                       err == ESP_OK                ? NULL
                       : err == ESP_ERR_INVALID_ARG ? "bad url or sha256 (64 hex digits)"
                                                    : esp_err_to_name(err),
                       NULL);
        }
    } else {
        cmd_result(id, false, "unknown op", NULL);
    }
    cJSON_Delete(j);
}

static void gatt_done(const char *result, void *arg)
{
    if (!publish("gatt/evt", result, (int)strlen(result), 1, false))
        ESP_LOGW(TAG, "gatt result not sent (broker down)");
}

static void handle_rx(const rx_msg_t *m)
{
    switch (m->kind) {
    case RX_CONFIG:
        handle_config(m->data);
        break;
    case RX_CMD:
        handle_cmd(m->data);
        break;
    case RX_GATT:
        gatt_submit(m->data, gatt_done, NULL);
        break;
    case RX_OVERSIZE: {
        char err[80], extra[40];
        snprintf(err, sizeof err, "message too large: %d bytes (max %d)", m->len, RX_MAX - 1);
        snprintf(extra, sizeof extra, "\"source\":\"%s\"", topic_name(m->topic));
        cmd_result(topic_name(m->topic), false, err, extra);
        break;
    }
    default:
        break;
    }
}

// ---- MQTT event handler (MQTT client task) --------------------------------------------

static void wake_reporter(void)
{
    rx_msg_t w = {.kind = RX_WAKE};
    if (s_rxq)
        xQueueSend(s_rxq, &w, 0);
}

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    esp_mqtt_event_handle_t ev = data;
    char t[96];
    switch ((esp_mqtt_event_id_t)id) {
    case MQTT_EVENT_CONNECTED:
        s_connected = true;
        s_state = "connected";
        s_conn_at_us = esp_timer_get_time();
        s_connects++;
        s_err[0] = 0;
        ESP_LOGI(TAG, "connected to broker");
        ble_scan_resync();               // whoever is listening now may not have our payloads
        topic(t, sizeof t, "config");
        esp_mqtt_client_subscribe(ev->client, t, 1);
        topic(t, sizeof t, "cmd");
        esp_mqtt_client_subscribe(ev->client, t, 1);
        topic(t, sizeof t, "gatt/req");
        esp_mqtt_client_subscribe(ev->client, t, 1);
        s_status_now = true;             // the reporter publishes it
        wake_reporter();
        break;
    case MQTT_EVENT_PUBLISHED:
        s_acked = ev->msg_id;
        break;
    case MQTT_EVENT_DISCONNECTED:
        if (s_connected)
            ESP_LOGW(TAG, "disconnected from broker");
        s_connected = false;
        s_state = "connecting";
        break;
    case MQTT_EVENT_ERROR:
        if (ev->error_handle->error_type == MQTT_ERROR_TYPE_CONNECTION_REFUSED)
            snprintf(s_err, sizeof s_err, "connection refused (code %d)", ev->error_handle->connect_return_code);
        else if (ev->error_handle->esp_transport_sock_errno)
            snprintf(s_err, sizeof s_err, "socket error %d", ev->error_handle->esp_transport_sock_errno);
        else
            snprintf(s_err, sizeof s_err, "transport error");
        s_state = "error";
        break;
    case MQTT_EVENT_DATA: {
        // Messages larger than the receive buffer arrive in fragments: reassemble. Only the first
        // fragment carries the topic.
        static char *rx;
        static int rx_total;
        static rx_kind_t rx_kind;
        if (ev->current_data_offset == 0) {
            free(rx);
            rx = NULL;
            char rx_topic[96];
            snprintf(rx_topic, sizeof rx_topic, "%.*s", ev->topic_len, ev->topic);
            size_t bl = strlen(s_base);
            const char *suffix = strncmp(rx_topic, s_base, bl) == 0 && rx_topic[bl] == '/' ? rx_topic + bl + 1 : "";
            rx_kind = strcmp(suffix, "config") == 0 ? RX_CONFIG
                      : strcmp(suffix, "cmd") == 0  ? RX_CMD
                      : strcmp(suffix, "gatt/req") == 0 ? RX_GATT
                                                        : RX_WAKE;
            rx_total = ev->total_data_len;
            if (rx_kind == RX_WAKE)
                break;                   // not ours
            if (rx_total >= RX_MAX) {
                ESP_LOGW(TAG, "%s: %d-byte message dropped (max %d)", suffix, rx_total, RX_MAX - 1);
                rx_msg_t m = {.kind = RX_OVERSIZE, .topic = rx_kind, .len = rx_total};
                if (!s_rxq || xQueueSend(s_rxq, &m, 0) != pdTRUE)
                    s_rx_dropped++;
                break;
            }
            rx = malloc(rx_total + 1);
            if (!rx) {
                ESP_LOGW(TAG, "%s: no memory for a %d-byte message", suffix, rx_total);
                s_rx_dropped++;
                break;
            }
        }
        if (!rx || ev->current_data_offset + ev->data_len > rx_total)
            break;
        memcpy(rx + ev->current_data_offset, ev->data, ev->data_len);
        if (ev->current_data_offset + ev->data_len < rx_total)
            break;
        rx[rx_total] = 0;
        if (rx_kind == RX_CONFIG && rx_total == 0) {   // empty retained config = cleared: ignore
            free(rx);
            rx = NULL;
            break;
        }
        rx_msg_t m = {.kind = rx_kind, .topic = rx_kind, .len = rx_total, .data = rx};
        if (s_rxq && xQueueSend(s_rxq, &m, 0) == pdTRUE) {
            rx = NULL;                   // the reporter frees it
        } else {
            ESP_LOGW(TAG, "incoming queue full: %s message dropped", topic_name(rx_kind));
            s_rx_dropped++;
            free(rx);
            rx = NULL;
        }
        break;
    }
    default:
        break;
    }
}

// ---- client lifecycle + reporter task ------------------------------------------------

static void client_stop(void)
{
    xSemaphoreTake(s_mx, portMAX_DELAY);
    esp_mqtt_client_handle_t h = s_client;
    s_client = NULL;                     // nobody publishes on it from here on
    s_connected = false;
    xSemaphoreGive(s_mx);
    if (!h)
        return;
    esp_mqtt_client_stop(h);             // waits for the client task, which never needs s_mx
    esp_mqtt_client_destroy(h);
}

static void client_start(const node_cfg_t *c)
{
    client_stop();
    if (!c->mqtt_uri[0]) {
        s_state = "off";
        return;
    }
    char shown[sizeof c->mqtt_uri];
    util_redact_url(shown, sizeof shown, c->mqtt_uri);
    if (strncmp(c->mqtt_uri, "mqtt://", 7) != 0) {
        snprintf(s_err, sizeof s_err, "only mqtt:// is supported (no TLS)");
        s_state = "error";
        ESP_LOGE(TAG, "%s: %s", shown, s_err);
        return;
    }
    static char will_topic[96];
    topic(will_topic, sizeof will_topic, "status");
    esp_mqtt_client_config_t mc = {
        .broker.address.uri = c->mqtt_uri,           // esp-mqtt copies the strings
        .credentials.client_id = g_node_id,
        .credentials.username = c->mqtt_user[0] ? c->mqtt_user : NULL,
        .credentials.authentication.password = c->mqtt_pass[0] ? c->mqtt_pass : NULL,
        .session.keepalive = 30,
        .session.last_will = {.topic = will_topic, .msg = "{\"state\":\"offline\"}", .qos = 1, .retain = 1},
        .network.reconnect_timeout_ms = 5000,
        .network.timeout_ms = 10000,
        .buffer.size = 2048,
        .buffer.out_size = MSG_BUF + 256,
        .task.stack_size = 6144,
    };
    esp_mqtt_client_handle_t h = esp_mqtt_client_init(&mc);
    if (!h) {
        snprintf(s_err, sizeof s_err, "client init failed (bad URI?)");
        s_state = "error";
        return;
    }
    esp_mqtt_client_register_event(h, ESP_EVENT_ANY_ID, on_event, NULL);
    xSemaphoreTake(s_mx, portMAX_DELAY);
    s_client = h;
    xSemaphoreGive(s_mx);
    esp_mqtt_client_start(h);
    s_state = "connecting";
    ESP_LOGI(TAG, "connecting to %s as %s", shown, g_node_id);
}

static void reporter_task(void *arg)
{
    char *buf = malloc(MSG_BUF);
    track_sample_t *samples = malloc(TRACK_BATCH_MAX * sizeof *samples);
    if (!buf || !samples) {
        ESP_LOGE(TAG, "out of memory for the reporter");
        vTaskDelete(NULL);
    }
    int64_t next_batch = 0, next_census = 0, next_tel = 0;
    uint32_t dropped_seen = 0;
    for (;;) {
        cfg_refresh();
        const node_cfg_t *c = s_cfg;
        if (s_restart && !s_sleeping) {
            s_restart = false;
            client_start(c);
        }
        int64_t now = esp_timer_get_time();
        if (now >= next_batch) {
            next_batch = now + (int64_t)c->batch_ms * 1000;
            int n;
            while ((n = ble_scan_track_drain(samples, TRACK_BATCH_MAX, 0)) > 0)
                publish_track(buf, samples, n);
            if (s_connected && (s_census_now || (c->census_s && now >= next_census))) {
                s_census_now = false;
                next_census = now + (int64_t)c->census_s * 1000000;
                publish_census(buf);
            }
            if (s_connected && now >= next_tel) {
                next_tel = now + (int64_t)c->telemetry_s * 1000000;
                publish_telemetry();
            }
        }
        if (s_status_now && s_connected) {
            s_status_now = false;
            publish_status();
        }
        if (s_rx_dropped != dropped_seen && s_connected) {
            uint32_t d = s_rx_dropped;
            char err[64];
            snprintf(err, sizeof err, "%lu incoming message(s) dropped (queue full or no memory)",
                     (unsigned long)(d - dropped_seen));
            dropped_seen = d;
            cmd_result("?", false, err, "\"source\":\"rx\"");
        }
        // Wait for an incoming message, or until the next batch is due.
        int64_t wait_ms = (next_batch - esp_timer_get_time()) / 1000;
        rx_msg_t m;
        if (xQueueReceive(s_rxq, &m, wait_ms > 0 ? pdMS_TO_TICKS(wait_ms) : 1) == pdTRUE) {
            handle_rx(&m);
            free(m.data);
        }
    }
}

esp_err_t mqtt_link_start(void)
{
    if (s_task) {                        // running: reconnect with the current settings
        s_restart = true;
        wake_reporter();
        return ESP_OK;
    }
    snprintf(s_base, sizeof s_base, "blegw/v1/%s", g_node_id);
    if (!s_mx)
        s_mx = xSemaphoreCreateMutex();
    if (!s_rxq)
        s_rxq = xQueueCreate(RX_QUEUE, sizeof(rx_msg_t));
    if (!s_cfg)
        s_cfg = calloc(1, sizeof *s_cfg);
    if (!s_mx || !s_rxq || !s_cfg)
        return ESP_ERR_NO_MEM;
    s_restart = true;
    if (xTaskCreate(reporter_task, "mqtt_rep", 6144, NULL, 4, &s_task) != pdPASS)
        return ESP_ERR_NO_MEM;
    return ESP_OK;
}

bool mqtt_link_connected(void) { return s_connected; }

void mqtt_link_sleep(const char *status_json, int len, uint32_t wait_ms)
{
    if (!s_mx)
        return;
    char t[96];
    topic(t, sizeof t, "status");
    xSemaphoreTake(s_mx, portMAX_DELAY);
    esp_mqtt_client_handle_t h = s_connected ? s_client : NULL;
    int id = h ? esp_mqtt_client_publish(h, t, status_json, len, 1, true) : -1;
    s_sleeping = true;                   // nothing else gets published or (re)started from now on
    xSemaphoreGive(s_mx);
    if (!h)
        return;
    for (uint32_t waited = 0; id > 0 && s_acked != id && waited < wait_ms; waited += 50)
        vTaskDelay(pdMS_TO_TICKS(50));
    xSemaphoreTake(s_mx, portMAX_DELAY);
    s_client = NULL;
    s_connected = false;
    xSemaphoreGive(s_mx);
    esp_mqtt_client_disconnect(h);       // clean DISCONNECT: the broker drops the last will
    vTaskDelay(pdMS_TO_TICKS(200));
    esp_mqtt_client_stop(h);
    s_state = "off";
}

void mqtt_link_get_info(mqtt_info_t *out)
{
    out->state = (const char *)s_state;
    out->connected_s = s_connected ? (uint32_t)((esp_timer_get_time() - s_conn_at_us) / 1000000) : 0;
    out->connects = s_connects;
    out->published = s_published;
    out->publish_failed = s_failed;
    out->seq = s_seq;
    strlcpy(out->last_error, s_err, sizeof out->last_error);
}
