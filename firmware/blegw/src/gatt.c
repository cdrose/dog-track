// Scripted GATT client sessions.
//
// The server (MQTT .../gatt/req) or a person on the bench (POST /api/v1/gatt) asks for a short session
// with one device: connect, run a few reads, optionally hold the link for a moment, disconnect. One
// session at a time; a hard TTL ends it whatever state it is in. The result comes back as one JSON
// document (MQTT .../gatt/evt, or the HTTP response).
//
// Many peripherals stop advertising while they are connected (some trackers do), so a session
// briefly hides the device from every gateway. The node therefore never starts one on its own: it
// only runs what it is asked to. Writes aren't supported.
//
// Result:
//   {"session":"..","addr":"..","ok":true,"reason":"done","t":<epoch ms>,"connect_ms":640,
//    "duration_ms":1210,"mtu":185,"rssi":-71,
//    "results":[{"op":"read","chr":"2a19","ok":true,"value":"3D"},{"op":"wait","ok":true,"ms":500}]}
// reason: done | busy | bad_request | not_ready | not_heard | connect_failed | timeout | disconnected

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "cJSON.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "host/ble_hs.h"
#include "host/ble_uuid.h"
#include "node.h"
#include "blegw_util.h"

static const char *TAG = "gatt";

#define MAX_OPS        8
#define MAX_VALUE      64          // bytes kept per read
#define TTL_DEFAULT_MS 15000
#define TTL_MAX_MS     60000
#define HEARD_WITHIN   30000       // target must have been heard this recently
#define RES_BUF        2048

#define EV_CONN  BIT0
#define EV_FAIL  BIT1
#define EV_DISC  BIT2
#define EV_OP    BIT3

typedef enum { OP_READ = 1, OP_WAIT } op_kind_t;

typedef struct {
    op_kind_t kind;
    ble_uuid_any_t uuid;
    char chr[40];
    uint32_t ms;
} gatt_op_t;

typedef struct {
    char session[40];
    char addr_s[18];
    uint8_t addr[6];               // printed order
    uint8_t addr_type;
    uint32_t ttl_ms, connect_ms;
    int nops;
    gatt_op_t ops[MAX_OPS];
    gatt_done_fn done;
    void *arg;
} gatt_req_t;

static QueueHandle_t s_q;
static EventGroupHandle_t s_ev;
static volatile bool s_busy;
static portMUX_TYPE s_mux = portMUX_INITIALIZER_UNLOCKED;
static gatt_stats_t s_stats;

// Filled in by the NimBLE host task callbacks, read by the session task.
static volatile uint16_t s_conn = BLE_HS_CONN_HANDLE_NONE;
static volatile int s_conn_status, s_disc_reason;
static volatile uint16_t s_mtu;
static volatile int s_op_status;
static uint8_t s_val[MAX_VALUE];
static volatile uint16_t s_val_len;
static volatile bool s_val_got;

bool gatt_active(void) { return s_busy; }

void gatt_get_stats(gatt_stats_t *out) { *out = s_stats; }

// ---- request parsing ---------------------------------------------------------------------

// "2a19" or "0x2A19" (16-bit), or a 128-bit UUID with or without dashes.
static bool parse_uuid(const char *s, ble_uuid_any_t *u)
{
    uint8_t b[16];                                 // printed order (most significant byte first)
    int n = util_parse_uuid(s, b);
    if (n == 2) {
        u->u16.u.type = BLE_UUID_TYPE_16;
        u->u16.value = (uint16_t)(b[0] << 8 | b[1]);
        return true;
    }
    if (n == 16) {
        u->u128.u.type = BLE_UUID_TYPE_128;
        for (int i = 0; i < 16; i++)
            u->u128.value[i] = b[15 - i];      // little-endian on air
        return true;
    }
    return false;
}

static void safe_copy(char *dst, size_t len, const char *src)
{
    size_t k = 0;
    for (; src && *src && k + 1 < len; src++)
        if ((*src >= 'A' && *src <= 'Z') || (*src >= 'a' && *src <= 'z') || (*src >= '0' && *src <= '9') ||
            *src == '-' || *src == '_')
            dst[k++] = *src;
    dst[k] = 0;
}

static const char *parse_req(const char *json, gatt_req_t *r)
{
    cJSON *j = cJSON_Parse(json);
    if (!cJSON_IsObject(j)) {
        cJSON_Delete(j);
        return "not a JSON object";
    }
    const char *err = NULL;
    safe_copy(r->session, sizeof r->session, cJSON_GetStringValue(cJSON_GetObjectItem(j, "session")));
    const cJSON *tgt = cJSON_GetObjectItem(j, "target");
    const char *addr = cJSON_GetStringValue(cJSON_GetObjectItem(tgt, "addr"));
    const char *type = cJSON_GetStringValue(cJSON_GetObjectItem(tgt, "type"));
    const cJSON *ttl = cJSON_GetObjectItem(j, "ttl_s"), *cms = cJSON_GetObjectItem(j, "connect_ms");
    const cJSON *script = cJSON_GetObjectItem(j, "script");
    // Range-check before converting: a huge or negative double doesn't fit a uint32_t.
    if (cJSON_IsNumber(ttl) && !(ttl->valuedouble >= 2 && ttl->valuedouble <= TTL_MAX_MS / 1000)) {
        err = "ttl_s must be 2..60";
        goto out;
    }
    if (cJSON_IsNumber(cms) && !(cms->valuedouble >= 500 && cms->valuedouble <= TTL_MAX_MS)) {
        err = "connect_ms must be 500..ttl";
        goto out;
    }
    r->ttl_ms = cJSON_IsNumber(ttl) ? (uint32_t)(ttl->valuedouble * 1000) : TTL_DEFAULT_MS;
    r->connect_ms = cJSON_IsNumber(cms) ? (uint32_t)cms->valuedouble : 5000;
    if (!addr || !util_parse_mac(addr, r->addr)) {
        err = "target.addr must look like C0:FF:EE:00:00:01";
        goto out;
    }
    strlcpy(r->addr_s, addr, sizeof r->addr_s);
    if (!type || strcmp(type, "random") == 0)
        r->addr_type = BLE_ADDR_RANDOM;
    else if (strcmp(type, "public") == 0)
        r->addr_type = BLE_ADDR_PUBLIC;
    else {
        err = "target.type must be random or public";
        goto out;
    }
    if (r->ttl_ms < 2000 || r->ttl_ms > TTL_MAX_MS) {
        err = "ttl_s must be 2..60";
        goto out;
    }
    if (r->connect_ms < 500 || r->connect_ms > r->ttl_ms) {
        err = "connect_ms must be 500..ttl";
        goto out;
    }
    if (!cJSON_IsArray(script)) {
        err = "script must be an array";
        goto out;
    }
    const cJSON *o;
    cJSON_ArrayForEach(o, script) {
        const char *op = cJSON_GetStringValue(cJSON_GetObjectItem(o, "op"));
        if (!op) {
            err = "every script step needs an op";
            goto out;
        }
        if (strcmp(op, "connect") == 0 || strcmp(op, "disconnect") == 0)
            continue;                              // implicit: every session connects and disconnects
        if (r->nops >= MAX_OPS) {
            err = "at most 8 steps";
            goto out;
        }
        gatt_op_t *g = &r->ops[r->nops];
        if (strcmp(op, "read") == 0) {
            const char *chr = cJSON_GetStringValue(cJSON_GetObjectItem(o, "chr"));
            if (!chr || !parse_uuid(chr, &g->uuid)) {
                err = "read needs chr: a 16-bit or 128-bit UUID";
                goto out;
            }
            g->kind = OP_READ;
            safe_copy(g->chr, sizeof g->chr, chr);
        } else if (strcmp(op, "wait") == 0) {
            const cJSON *ms = cJSON_GetObjectItem(o, "ms");
            if (!cJSON_IsNumber(ms) || ms->valuedouble < 0 || ms->valuedouble > TTL_MAX_MS) {
                err = "wait needs ms";
                goto out;
            }
            g->kind = OP_WAIT;
            g->ms = (uint32_t)ms->valuedouble;
        } else {
            err = "unsupported op (read, wait)";
            goto out;
        }
        r->nops++;
    }
out:
    cJSON_Delete(j);
    return err;
}

// ---- results -------------------------------------------------------------------------------

// The results array is at most MAX_OPS + 1 short entries, so RES_BUF leaves room for this tail.
static void finish(gatt_req_t *r, char *buf, size_t o, bool ok, const char *reason, int64_t t0_us, int connect_ms)
{
    if (o == 0)                                    // rejected before anything ran
        o = util_appendf(buf, RES_BUF, 0, "{\"results\":[");
    o = util_appendf(buf, RES_BUF, o,
                     "],\"session\":\"%s\",\"addr\":\"%s\",\"ok\":%s,\"reason\":\"%s\",\"t\":%lld,\"connect_ms\":%d,"
                     "\"duration_ms\":%lld,\"mtu\":%u",
                     r->session, r->addr_s, ok ? "true" : "false", reason, node_epoch_ms(), connect_ms,
                     t0_us ? (esp_timer_get_time() - t0_us) / 1000 : 0, (unsigned)s_mtu);
    util_appendf(buf, RES_BUF, o, "}");
    r->done(buf, r->arg);
}

static void reject(gatt_req_t *r, const char *reason, const char *detail)
{
    char *buf = malloc(RES_BUF);
    if (!buf) {
        r->done("{\"ok\":false,\"reason\":\"no_mem\"}", r->arg);
        return;
    }
    size_t o = util_appendf(buf, RES_BUF, 0, "{\"error\":\"%s\",\"results\":[", detail ? detail : reason);
    s_mtu = 0;
    finish(r, buf, o, false, reason, 0, 0);
    free(buf);
    s_stats.rejected++;
}

// ---- NimBLE callbacks (host task) --------------------------------------------------------------

static int gap_cb(struct ble_gap_event *ev, void *arg)
{
    switch (ev->type) {
    case BLE_GAP_EVENT_CONNECT:
        s_conn_status = ev->connect.status;
        if (ev->connect.status == 0) {
            s_conn = ev->connect.conn_handle;
            xEventGroupSetBits(s_ev, EV_CONN);
        } else {
            xEventGroupSetBits(s_ev, EV_FAIL);
        }
        return 0;
    case BLE_GAP_EVENT_DISCONNECT:
        s_disc_reason = ev->disconnect.reason;
        s_conn = BLE_HS_CONN_HANDLE_NONE;
        xEventGroupSetBits(s_ev, EV_DISC);
        return 0;
    default:
        return 0;
    }
}

static int mtu_cb(uint16_t conn, const struct ble_gatt_error *e, uint16_t mtu, void *arg)
{
    if (e->status == 0)
        s_mtu = mtu;
    xEventGroupSetBits(s_ev, EV_OP);
    return 0;
}

static int read_cb(uint16_t conn, const struct ble_gatt_error *e, struct ble_gatt_attr *attr, void *arg)
{
    if (e->status == 0) {                          // one call per attribute, then BLE_HS_EDONE
        if (attr && !s_val_got) {
            uint16_t n = OS_MBUF_PKTLEN(attr->om);
            if (n > MAX_VALUE)
                n = MAX_VALUE;
            os_mbuf_copydata(attr->om, 0, n, s_val);
            s_val_len = n;
            s_val_got = true;
        }
        return 0;
    }
    s_op_status = (e->status == BLE_HS_EDONE) ? 0 : e->status;
    xEventGroupSetBits(s_ev, EV_OP);
    return 0;
}

// ---- the session ---------------------------------------------------------------------------

static uint32_t left_ms(int64_t deadline_us)
{
    int64_t d = deadline_us - esp_timer_get_time();
    return d > 0 ? (uint32_t)(d / 1000) : 0;
}

// Wait for any of bits (or a disconnect) until the deadline. Returns the bits that were set.
static EventBits_t wait_for(EventBits_t bits, uint32_t ms)
{
    return xEventGroupWaitBits(s_ev, bits | EV_DISC, pdTRUE, pdFALSE, pdMS_TO_TICKS(ms)) & (bits | EV_DISC);
}

static bool run(gatt_req_t *r, char *buf)
{
    int64_t t0 = esp_timer_get_time(), deadline = t0 + (int64_t)r->ttl_ms * 1000;
    size_t o = util_appendf(buf, RES_BUF, 0, "{\"results\":[");
    const char *reason = "done";
    bool ok = false;
    int connect_ms = 0;
    s_mtu = 0;
    s_conn = BLE_HS_CONN_HANDLE_NONE;
    xEventGroupClearBits(s_ev, EV_CONN | EV_FAIL | EV_DISC | EV_OP);

    ble_addr_t peer = {.type = r->addr_type};
    for (int k = 0; k < 6; k++)
        peer.val[k] = r->addr[5 - k];
    ble_scan_pause();
    int rc = ble_gap_connect(ble_scan_own_addr_type(), &peer, (int32_t)r->connect_ms, NULL, gap_cb, NULL);
    if (rc != 0) {
        ble_scan_resume();
        ESP_LOGW(TAG, "%s: ble_gap_connect rc=%d", r->addr_s, rc);
        o = util_appendf(buf, RES_BUF, 0, "{\"error\":\"ble_gap_connect rc=%d\",\"results\":[", rc);
        finish(r, buf, o, false, "connect_failed", t0, 0);
        return false;
    }
    EventBits_t b = xEventGroupWaitBits(s_ev, EV_CONN | EV_FAIL, pdTRUE, pdFALSE,
                                        pdMS_TO_TICKS(r->connect_ms + 1500));
    connect_ms = (int)((esp_timer_get_time() - t0) / 1000);
    if (!(b & EV_CONN)) {
        if (!(b & EV_FAIL))
            ble_gap_conn_cancel();
        ble_scan_resume();
        reason = (b & EV_FAIL) && s_conn_status != BLE_HS_ETIMEOUT ? "connect_failed" : "timeout";
        ESP_LOGW(TAG, "%s: no connection (%s, status %d)", r->addr_s, reason, s_conn_status);
        finish(r, buf, o, false, reason, t0, connect_ms);
        return false;
    }
    ble_scan_resume();                             // keep observing while connected
    ESP_LOGI(TAG, "%s: connected in %d ms", r->addr_s, connect_ms);

    if (ble_gattc_exchange_mtu(s_conn, mtu_cb, NULL) == 0)
        wait_for(EV_OP, left_ms(deadline) < 3000 ? left_ms(deadline) : 3000);

    bool first = true;
    for (int i = 0; i < r->nops; i++) {
        gatt_op_t *g = &r->ops[i];
        if (s_conn == BLE_HS_CONN_HANDLE_NONE) {
            reason = "disconnected";
            break;
        }
        if (!left_ms(deadline)) {
            reason = "timeout";
            break;
        }
        if (g->kind == OP_WAIT) {
            uint32_t ms = g->ms < left_ms(deadline) ? g->ms : left_ms(deadline);
            if (wait_for(0, ms) & EV_DISC) {
                reason = "disconnected";
                break;
            }
            o = util_appendf(buf, RES_BUF, o, "%s{\"op\":\"wait\",\"ok\":true,\"ms\":%lu}", first ? "" : ",",
                             (unsigned long)ms);
            first = false;
            continue;
        }
        s_val_got = false;
        s_val_len = 0;
        s_op_status = -1;
        xEventGroupClearBits(s_ev, EV_OP);
        rc = ble_gattc_read_by_uuid(s_conn, 1, 0xffff, &g->uuid.u, read_cb, NULL);
        int status = rc;
        if (rc == 0) {
            EventBits_t w = wait_for(EV_OP, left_ms(deadline));
            if (w & EV_DISC) {
                reason = "disconnected";
                break;
            }
            if (!(w & EV_OP)) {
                reason = "timeout";
                break;
            }
            status = s_op_status;
        }
        if (status == 0 && s_val_got) {
            char hex[MAX_VALUE * 2 + 1];
            util_hex(hex, s_val, s_val_len);
            o = util_appendf(buf, RES_BUF, o, "%s{\"op\":\"read\",\"chr\":\"%s\",\"ok\":true,\"value\":\"%s\"}",
                             first ? "" : ",", g->chr, hex);
        } else {
            o = util_appendf(buf, RES_BUF, o, "%s{\"op\":\"read\",\"chr\":\"%s\",\"ok\":false,\"error\":%d}",
                             first ? "" : ",", g->chr, status == 0 ? BLE_HS_ENOENT : status);
        }
        first = false;
    }
    ok = strcmp(reason, "done") == 0;

    int8_t rssi = 0;
    if (s_conn != BLE_HS_CONN_HANDLE_NONE && ble_gap_conn_rssi(s_conn, &rssi) == 0)
        o = util_appendf(buf, RES_BUF, o, "%s{\"op\":\"rssi\",\"ok\":true,\"value\":%d}", first ? "" : ",", rssi);
    if (s_conn != BLE_HS_CONN_HANDLE_NONE) {
        ble_gap_terminate(s_conn, BLE_ERR_REM_USER_CONN_TERM);
        if (!(wait_for(0, 3000) & EV_DISC))
            ESP_LOGW(TAG, "%s: no disconnect event", r->addr_s);
    }
    ble_scan_resume();
    ESP_LOGI(TAG, "%s: session %s %s in %lld ms", r->addr_s, r->session, reason, (esp_timer_get_time() - t0) / 1000);
    finish(r, buf, o, ok, reason, t0, connect_ms);
    return ok;
}

static void gatt_task(void *arg)
{
    char *buf = malloc(RES_BUF);
    gatt_req_t *r;
    for (;;) {
        if (xQueueReceive(s_q, &r, portMAX_DELAY) != pdTRUE)
            continue;
        s_stats.sessions++;
        if (!buf) {
            reject(r, "no_mem", NULL);
        } else {
            if (run(r, buf))
                s_stats.ok++;
            else
                s_stats.failed++;
        }
        free(r);
        s_busy = false;
    }
}

// ---- API -----------------------------------------------------------------------------------

void gatt_submit(const char *json, gatt_done_fn done, void *arg)
{
    gatt_req_t *r = calloc(1, sizeof *r);
    if (!r) {
        done("{\"ok\":false,\"reason\":\"no_mem\"}", arg);
        return;
    }
    r->done = done;
    r->arg = arg;
    const char *err = parse_req(json, r);
    if (err) {
        reject(r, "bad_request", err);
        free(r);
        return;
    }
    if (!s_q || !ble_scan_ready()) {
        reject(r, "not_ready", NULL);
        free(r);
        return;
    }
    int32_t age = ble_scan_age_ms(r->addr);
    if (age < 0 || age > HEARD_WITHIN) {
        reject(r, "not_heard", NULL);
        free(r);
        return;
    }
    bool take = false;
    taskENTER_CRITICAL(&s_mux);
    if (!s_busy)
        take = s_busy = true;
    taskEXIT_CRITICAL(&s_mux);
    if (!take) {
        reject(r, "busy", NULL);
        free(r);
        return;
    }
    if (xQueueSend(s_q, &r, 0) != pdTRUE) {
        s_busy = false;
        reject(r, "busy", NULL);
        free(r);
    }
}

esp_err_t gatt_init(void)
{
    s_q = xQueueCreate(1, sizeof(gatt_req_t *));
    s_ev = xEventGroupCreate();
    if (!s_q || !s_ev || xTaskCreate(gatt_task, "gatt", 4096, NULL, 5, NULL) != pdPASS)
        return ESP_ERR_NO_MEM;
    return ESP_OK;
}
