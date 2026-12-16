// HTTP server: status page plus the node's JSON API (/api/v1).
//
//   GET  /                     status page (src/web/index.html, embedded in the image)
//   GET  /api/v1/info          node id, MAC, firmware, adopted or not (always open: used to find nodes)
//   POST /api/v1/claim         {"token":"...","mqtt":{"uri":..,"user":..,"pass":..}}  adopt (see auth.c;
//                              an unadopted node accepts this only in the first 30 min after boot)
//   GET  /api/v1/status        node, Wi-Fi, BLE, OTA and memory state
//   GET  /api/v1/devices       BLE devices heard (?max_age=60 seconds, default 300, 0 = all)
//   GET  /api/v1/wifi/scan     nearby Wi-Fi networks (blocks ~3 s)
//   POST /api/v1/wifi          {"ssid":"...","password":"..."}  store credentials and reboot
//   POST /api/v1/reboot
//   GET  /api/v1/config        node config (MQTT password masked)
//   PUT  /api/v1/config        merge JSON into the config: {"mqtt":{"uri":..},"track":[..],...}
//   POST /api/v1/gatt          run a scripted GATT session (gatt.c) and return its result. The HTTP
//                              server handles one request at a time, so it answers nothing else until
//                              the session ends (up to its TTL, at most 60 s)
//   GET  /api/v1/power         battery/panel voltages and power mode (power.c)
//   POST /api/v1/power         {"stay_awake_min":N}  hold off deep sleep for N minutes (0 cancels)
//   GET  /api/v1/adc           diagnostic: raw and calibrated mV on every ADC1 pin (GPIO32-39; GPIO1-4 on a C3)
//   + the OTA endpoints in ota.c
//
// Once the node is adopted, everything under /api/v1 except /info needs the access token (auth.c).
// The page itself is static and asks for the token when the API answers 401.

#include <stdlib.h>
#include <string.h>
#include "cJSON.h"
#include "esp_app_desc.h"
#include "esp_chip_info.h"
#include "esp_heap_caps.h"
#include "esp_idf_version.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "config.h"
#include "node.h"
#include "blegw_util.h"

static const char *TAG = "web";

extern const char index_html_start[] asm("_binary_index_html_start");
extern const char index_html_end[] asm("_binary_index_html_end");

static httpd_handle_t s_srv;

bool web_running(void) { return s_srv != NULL; }

esp_err_t web_send_json(httpd_req_t *req, const char *status, const char *json)
{
    httpd_resp_set_status(req, status);
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_sendstr(req, json);
}

esp_err_t web_send_error(httpd_req_t *req, const char *status, const char *msg)
{
    char esc[200], json[240];
    util_json_escape(esc, sizeof esc, msg);
    snprintf(json, sizeof json, "{\"ok\":false,\"error\":\"%s\"}", esc);
    return web_send_json(req, status, json);
}

int web_read_body(httpd_req_t *req, char *buf, size_t max, const char *usage)
{
    if (req->content_len <= 0 || req->content_len >= max) {
        web_send_error(req, req->content_len <= 0 ? "400 Bad Request" : "413 Payload Too Large", usage);
        return -1;
    }
    int got = 0, timeouts = 0;
    while (got < (int)req->content_len) {
        int n = httpd_req_recv(req, buf + got, req->content_len - got);
        if (n == HTTPD_SOCK_ERR_TIMEOUT && ++timeouts <= 3)
            continue;                 // slow client: try again, a few times
        if (n <= 0) {
            web_send_error(req, "400 Bad Request", "body not received");
            return -1;
        }
        got += n;
    }
    buf[got] = 0;
    return got;
}

static esp_err_t index_get(httpd_req_t *req)
{
    httpd_resp_set_type(req, "text/html; charset=utf-8");
    // EMBED_TXTFILES appends a NUL terminator; don't send it.
    return httpd_resp_send(req, index_html_start, index_html_end - index_html_start - 1);
}

static const char *chip_model_str(esp_chip_model_t m)
{
    switch (m) {
    case CHIP_ESP32:   return "ESP32";
    case CHIP_ESP32S2: return "ESP32-S2";
    case CHIP_ESP32S3: return "ESP32-S3";
    case CHIP_ESP32C3: return "ESP32-C3";
    case CHIP_ESP32C6: return "ESP32-C6";
    default:           return "ESP32-?";
    }
}

static esp_err_t status_get(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    const esp_app_desc_t *app = esp_app_get_description();
    esp_chip_info_t chip;
    esp_chip_info(&chip);
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    wifi_info_t w;
    wifi_mgr_get_info(&w);
    ble_stats_t b;
    ble_scan_get_stats(&b);
    node_cfg_t *cfg = malloc(sizeof *cfg);
    if (!cfg)
        return web_send_error(req, "503 Service Unavailable", "out of memory");
    cfg_snapshot(cfg);

    cJSON *root = cJSON_CreateObject();
    cJSON_AddStringToObject(root, "node_id", g_node_id);
    char macs[18];
    util_fmt_mac(macs, mac);
    cJSON_AddStringToObject(root, "mac", macs);
    cJSON_AddNumberToObject(root, "uptime_s", (double)(esp_timer_get_time() / 1000000));
    cJSON_AddStringToObject(root, "reset_reason", node_reset_reason_str());
    cJSON_AddBoolToObject(root, "adopted", auth_claimed());

    cJSON *fw = cJSON_AddObjectToObject(root, "firmware");
    cJSON_AddStringToObject(fw, "project", app->project_name);
    cJSON_AddStringToObject(fw, "version", app->version);
    char built[40];
    snprintf(built, sizeof built, "%s %s", app->date, app->time);
    cJSON_AddStringToObject(fw, "built", built);
    cJSON_AddStringToObject(fw, "idf", esp_get_idf_version());
    cJSON_AddStringToObject(fw, "partition", esp_ota_get_running_partition()->label);
    cJSON_AddBoolToObject(fw, "pending_verify", ota_pending_verify());
    cJSON_AddStringToObject(fw, "ota_status", ota_status_str());

    cJSON *hw = cJSON_AddObjectToObject(root, "chip");
    cJSON_AddStringToObject(hw, "model", chip_model_str(chip.model));
    char rev[8];
    snprintf(rev, sizeof rev, "v%d.%d", chip.revision / 100, chip.revision % 100);
    cJSON_AddStringToObject(hw, "revision", rev);
    cJSON_AddNumberToObject(hw, "cores", chip.cores);

    cJSON *mem = cJSON_AddObjectToObject(root, "memory");
    cJSON_AddNumberToObject(mem, "heap_free", esp_get_free_heap_size());
    cJSON_AddNumberToObject(mem, "heap_min", esp_get_minimum_free_heap_size());
    cJSON_AddNumberToObject(mem, "largest_block", heap_caps_get_largest_free_block(MALLOC_CAP_8BIT));

    cJSON *wj = cJSON_AddObjectToObject(root, "wifi");
    cJSON_AddStringToObject(wj, "state", wifi_state_str(w.state));
    cJSON_AddStringToObject(wj, "ssid", w.ssid);
    cJSON_AddStringToObject(wj, "ip", w.ip);
    cJSON_AddNumberToObject(wj, "rssi", w.rssi);
    cJSON_AddNumberToObject(wj, "channel", w.channel);
    cJSON_AddNumberToObject(wj, "connected_s", w.connected_s);
    cJSON_AddNumberToObject(wj, "disconnects", w.disconnects);
    cJSON_AddBoolToObject(wj, "provisioning_ap", w.ap_active);

    cJSON *bj = cJSON_AddObjectToObject(root, "ble");
    cJSON_AddBoolToObject(bj, "scanning", b.running);
    cJSON_AddNumberToObject(bj, "adv_total", b.adv_total);
    cJSON_AddNumberToObject(bj, "adv_per_s", b.adv_per_s);
    cJSON_AddNumberToObject(bj, "devices", b.devices);
    cJSON_AddNumberToObject(bj, "capacity", b.capacity);
    cJSON_AddNumberToObject(bj, "scan_restarts", b.restarts);
    cJSON_AddNumberToObject(bj, "track_rules", b.track_rules);
    cJSON_AddNumberToObject(bj, "track_queued", b.track_queued);
    cJSON_AddNumberToObject(bj, "track_dropped", b.track_dropped);

    mqtt_info_t m;
    mqtt_link_get_info(&m);
    cJSON *mj = cJSON_AddObjectToObject(root, "mqtt");
    cJSON_AddStringToObject(mj, "state", m.state);
    char uri[sizeof cfg->mqtt_uri];
    util_redact_url(uri, sizeof uri, cfg->mqtt_uri);
    cJSON_AddStringToObject(mj, "uri", uri);
    cJSON_AddNumberToObject(mj, "connected_s", m.connected_s);
    cJSON_AddNumberToObject(mj, "connects", m.connects);
    cJSON_AddNumberToObject(mj, "published", m.published);
    cJSON_AddNumberToObject(mj, "publish_failed", m.publish_failed);
    cJSON_AddNumberToObject(mj, "adv_seq", m.seq);
    cJSON_AddStringToObject(mj, "last_error", m.last_error);
    char topic[48];
    snprintf(topic, sizeof topic, "blegw/v1/%s/", g_node_id);
    cJSON_AddStringToObject(mj, "topic_prefix", topic);

    cJSON *tj = cJSON_AddObjectToObject(root, "time");
    cJSON_AddBoolToObject(tj, "synced", node_time_synced());
    cJSON_AddNumberToObject(tj, "epoch_ms", (double)node_epoch_ms());
    cJSON_AddStringToObject(root, "name", cfg->name);
    cJSON_AddNumberToObject(root, "config_version", cfg->version);
    free(cfg);
    char pw[200];
    power_json(pw, sizeof pw);
    cJSON *pj = cJSON_Parse(pw);
    if (pj)
        cJSON_AddItemToObject(root, "power", pj);

    char *s = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (!s)
        return web_send_error(req, "503 Service Unavailable", "out of memory");
    esp_err_t r = web_send_json(req, "200 OK", s);
    cJSON_free(s);
    return r;
}

static esp_err_t devices_get(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    uint32_t max_age = 300;
    char q[32], v[12];
    if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK &&
        httpd_query_key_value(q, "max_age", v, sizeof v) == ESP_OK)
        max_age = strtoul(v, NULL, 10);
    return ble_scan_send_devices_json(req, max_age);
}

static esp_err_t wifi_scan_get(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    char *buf = malloc(2048);
    if (!buf)
        return web_send_error(req, "503 Service Unavailable", "out of memory");
    esp_err_t err = wifi_mgr_scan_json(buf, 2048);
    esp_err_t r = err == ESP_OK ? web_send_json(req, "200 OK", buf)
                                : web_send_error(req, "503 Service Unavailable", esp_err_to_name(err));
    free(buf);
    return r;
}

static esp_err_t wifi_post(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    char body[256];
    if (web_read_body(req, body, sizeof body, "expected JSON {\"ssid\":\"...\",\"password\":\"...\"}") < 0)
        return ESP_OK;
    cJSON *j = cJSON_Parse(body);
    const cJSON *ssid = cJSON_GetObjectItem(j, "ssid");
    const cJSON *pass = cJSON_GetObjectItem(j, "password");
    esp_err_t err = ESP_ERR_INVALID_ARG;
    if (cJSON_IsString(ssid))
        err = wifi_mgr_set_credentials(ssid->valuestring, cJSON_IsString(pass) ? pass->valuestring : "");
    cJSON_Delete(j);
    if (err != ESP_OK)
        return web_send_error(req, "400 Bad Request", "invalid ssid/password");
    web_send_json(req, "200 OK", "{\"ok\":true,\"rebooting\":true}");
    node_restart_later(1500);
    return ESP_OK;
}

static esp_err_t config_get(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    char *s = cfg_to_json(true);
    if (!s)
        return web_send_error(req, "503 Service Unavailable", "out of memory");
    esp_err_t r = web_send_json(req, "200 OK", s);
    cJSON_free(s);
    return r;
}

// PUT/POST /api/v1/config: merge the JSON body into the config (see config.h), save, apply.
static esp_err_t config_put(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    const size_t max = 6001;
    char *body = malloc(max);
    if (!body)
        return web_send_error(req, "503 Service Unavailable", "out of memory");
    if (web_read_body(req, body, max, "expected a JSON body (max 6000 bytes)") < 0) {
        free(body);
        return ESP_OK;
    }
    char err[96];
    bool mq = false;
    esp_err_t e = cfg_apply_json(body, false, &mq, err, sizeof err);
    free(body);
    if (e != ESP_OK)
        return web_send_error(req, e == ESP_ERR_INVALID_ARG || e == ESP_ERR_INVALID_SIZE ? "400 Bad Request"
                                                                                         : "500 Internal Server Error", err);
    if (mq)
        mqtt_link_start();          // reconnect with the new broker settings
    return config_get(req);
}

// Open endpoint: enough to recognise a node and see whether it can be adopted. Nothing secret.
static esp_err_t info_get(httpd_req_t *req)
{
    const esp_app_desc_t *app = esp_app_get_description();
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    cJSON *root = cJSON_CreateObject();
    cJSON_AddStringToObject(root, "node_id", g_node_id);
    char macs[18];
    util_fmt_mac(macs, mac);
    cJSON_AddStringToObject(root, "mac", macs);
    cJSON_AddStringToObject(root, "project", app->project_name);
    cJSON_AddStringToObject(root, "fw", app->version);
    cJSON_AddBoolToObject(root, "adopted", auth_claimed());
    char *s = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (!s)
        return web_send_error(req, "503 Service Unavailable", "out of memory");
    esp_err_t r = web_send_json(req, "200 OK", s);
    cJSON_free(s);
    return r;
}

// Adopt the node: set its access token and (optionally) its broker settings in one step. A node that is
// already adopted only accepts this with its current token, so the server can re-key it. An unadopted
// node only accepts it during the first 30 minutes after boot (power-cycle it to reopen the window).
static esp_err_t claim_post(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    if (!auth_claim_open())
        return web_send_error(req, "403 Forbidden",
                              "adoption is only accepted in the first 30 minutes after boot: power-cycle the node and retry");
    char body[640];
    if (web_read_body(req, body, sizeof body, "expected JSON {\"token\":\"...\",\"mqtt\":{...}}") < 0)
        return ESP_OK;
    cJSON *j = cJSON_Parse(body);
    const cJSON *tok = cJSON_GetObjectItem(j, "token");
    const cJSON *mq = cJSON_GetObjectItem(j, "mqtt");
    if (!cJSON_IsString(tok) || !auth_token_valid(tok->valuestring) || (mq && !cJSON_IsObject(mq))) {
        cJSON_Delete(j);
        return web_send_error(req, "400 Bad Request", "token must be 32..128 printable characters, mqtt an object");
    }
    bool mq_changed = false;
    if (mq) {
        cJSON *wrap = cJSON_CreateObject();
        cJSON_AddItemReferenceToObject(wrap, "mqtt", (cJSON *)mq);
        char *mjson = cJSON_PrintUnformatted(wrap);
        cJSON_Delete(wrap);
        char err[96] = "out of memory";
        esp_err_t e = mjson ? cfg_apply_json(mjson, false, &mq_changed, err, sizeof err) : ESP_ERR_NO_MEM;
        cJSON_free(mjson);
        if (e != ESP_OK) {
            cJSON_Delete(j);
            return web_send_error(req, "400 Bad Request", err);
        }
    }
    esp_err_t e = auth_set_token(tok->valuestring);
    cJSON_Delete(j);
    if (e != ESP_OK)
        return web_send_error(req, "500 Internal Server Error", "could not store the token");
    if (mq_changed)
        mqtt_link_start();
    char json[96];
    snprintf(json, sizeof json, "{\"ok\":true,\"node_id\":\"%s\",\"adopted\":true}", g_node_id);
    return web_send_json(req, "200 OK", json);
}

// POST /api/v1/gatt: same request as MQTT .../gatt/req. httpd runs one handler at a time, so a
// static slot is enough; it also stays valid if a session ever outlives the wait below. The handler
// waits for the session to end, and the HTTP server serves nothing else meanwhile (sessions are
// short, at most 60 s, and meant for testing from the bench: the server uses MQTT).
static SemaphoreHandle_t s_gatt_sem;
static char *s_gatt_res;

static void gatt_http_done(const char *result, void *arg)
{
    free(s_gatt_res);
    s_gatt_res = strdup(result);
    xSemaphoreGive(s_gatt_sem);
}

static esp_err_t gatt_post(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    char body[1024];
    if (web_read_body(req, body, sizeof body, "expected a JSON body (max 1023 bytes)") < 0)
        return ESP_OK;
    if (!s_gatt_sem && !(s_gatt_sem = xSemaphoreCreateBinary()))
        return web_send_error(req, "503 Service Unavailable", "out of memory");
    xSemaphoreTake(s_gatt_sem, 0);
    gatt_submit(body, gatt_http_done, NULL);
    if (xSemaphoreTake(s_gatt_sem, pdMS_TO_TICKS(75000)) != pdTRUE)
        return web_send_error(req, "504 Gateway Timeout", "session did not finish");
    esp_err_t r = web_send_json(req, "200 OK", s_gatt_res ? s_gatt_res : "{\"ok\":false,\"reason\":\"no_mem\"}");
    free(s_gatt_res);
    s_gatt_res = NULL;
    return r;
}

static esp_err_t power_get(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    char pw[200];
    power_json(pw, sizeof pw);
    return web_send_json(req, "200 OK", pw);
}

static esp_err_t adc_get(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    char buf[512];
    power_adc_scan_json(buf, sizeof buf);
    return web_send_json(req, "200 OK", buf);
}

static esp_err_t power_post(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    char body[128];
    if (web_read_body(req, body, sizeof body, "expected {stay_awake_min: N}") < 0)
        return ESP_OK;
    cJSON *j = cJSON_Parse(body);
    const cJSON *m = cJSON_GetObjectItem(j, "stay_awake_min");
    bool ok = cJSON_IsNumber(m) && m->valueint >= 0;
    if (ok)
        power_stay_awake((uint32_t)m->valueint);
    cJSON_Delete(j);
    if (!ok)
        return web_send_error(req, "400 Bad Request", "expected {stay_awake_min: N}");
    return power_get(req);
}

static esp_err_t reboot_post(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    web_send_json(req, "200 OK", "{\"ok\":true,\"rebooting\":true}");
    node_restart_later(500);
    return ESP_OK;
}

esp_err_t web_start(void)
{
    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.max_uri_handlers = 24;
    cfg.stack_size = 8192;
    cfg.lru_purge_enable = true;
    cfg.recv_wait_timeout = 10;
    cfg.send_wait_timeout = 10;
    esp_err_t err = httpd_start(&s_srv, &cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "httpd_start: %s", esp_err_to_name(err));
        s_srv = NULL;
        return err;
    }
    const httpd_uri_t uris[] = {
        {.uri = "/", .method = HTTP_GET, .handler = index_get},
        {.uri = "/api/v1/info", .method = HTTP_GET, .handler = info_get},
        {.uri = "/api/v1/claim", .method = HTTP_POST, .handler = claim_post},
        {.uri = "/api/v1/status", .method = HTTP_GET, .handler = status_get},
        {.uri = "/api/v1/devices", .method = HTTP_GET, .handler = devices_get},
        {.uri = "/api/v1/wifi/scan", .method = HTTP_GET, .handler = wifi_scan_get},
        {.uri = "/api/v1/wifi", .method = HTTP_POST, .handler = wifi_post},
        {.uri = "/api/v1/reboot", .method = HTTP_POST, .handler = reboot_post},
        {.uri = "/api/v1/config", .method = HTTP_GET, .handler = config_get},
        {.uri = "/api/v1/config", .method = HTTP_PUT, .handler = config_put},
        {.uri = "/api/v1/config", .method = HTTP_POST, .handler = config_put},
        {.uri = "/api/v1/gatt", .method = HTTP_POST, .handler = gatt_post},
        {.uri = "/api/v1/power", .method = HTTP_GET, .handler = power_get},
        {.uri = "/api/v1/power", .method = HTTP_POST, .handler = power_post},
        {.uri = "/api/v1/adc", .method = HTTP_GET, .handler = adc_get},
    };
    for (size_t i = 0; i < sizeof uris / sizeof uris[0]; i++)
        ESP_ERROR_CHECK(httpd_register_uri_handler(s_srv, &uris[i]));
    ota_register_handlers(s_srv);
    ESP_LOGI(TAG, "HTTP server on port %d", cfg.server_port);
    return ESP_OK;
}
