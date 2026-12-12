// Over-the-air firmware updates.
//
//   POST /api/v1/ota          raw .bin as the request body (curl --data-binary @firmware.bin ...)
//                             The image must be a blegw build; add ?force=1 to skip that check.
//                             Optional integrity check: ?sha256=<hex> or the header X-SHA256: <hex>.
//   POST /api/v1/ota/url      {"url":"http://server/fw/blegw.bin","sha256":"<hex>"}  the node pulls the
//                             image itself (sha256 optional)
//   GET  /api/v1/ota          partition / update state
//
// sha256 is the digest of the whole .bin file (what `sha256sum firmware.bin` prints). When it is
// given, the node reads the written image back from flash and makes it the boot image only if the
// digest matches. A plain-http pull without sha256 trusts the network path completely: use that on
// a trusted network only.
//
// The bootloader has rollback enabled: a new image boots "pending verify" and must call
// ota_confirm_or_rollback(true) (main.c does that once its health check passes). Otherwise the
// previous image comes back.

#include <string.h>
#include <sys/param.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "cJSON.h"
#include "esp_app_desc.h"
#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_https_ota.h"
#include "esp_image_format.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_timer.h"
#include "mbedtls/sha256.h"
#include "node.h"
#include "blegw_util.h"

static const char *TAG = "ota";

#define CHUNK 4096

static volatile bool s_busy;
static portMUX_TYPE s_mux = portMUX_INITIALIZER_UNLOCKED;
static char s_status[128] = "idle";   // last byte is never written: always terminated

const char *ota_status_str(void) { return s_status; }
bool ota_busy(void) { return s_busy; }

// Atomic test-and-set of the busy flag: only one update at a time, whoever asks.
static bool busy_take(void)
{
    bool ok;
    taskENTER_CRITICAL(&s_mux);
    ok = !s_busy;
    if (ok)
        s_busy = true;
    taskEXIT_CRITICAL(&s_mux);
    return ok;
}

static void set_status(const char *fmt, const char *arg)
{
    snprintf(s_status, sizeof s_status, fmt, arg);
    ESP_LOGI(TAG, "%s", s_status);
}

bool ota_pending_verify(void)
{
    esp_ota_img_states_t st;
    return esp_ota_get_state_partition(esp_ota_get_running_partition(), &st) == ESP_OK &&
           st == ESP_OTA_IMG_PENDING_VERIFY;
}

void ota_confirm_or_rollback(bool healthy)
{
    if (!ota_pending_verify())
        return;
    if (healthy) {
        esp_ota_mark_app_valid_cancel_rollback();
        set_status("%s", "new image confirmed");
    } else {
        ESP_LOGE(TAG, "new image failed its health check - rolling back");
        esp_ota_mark_app_invalid_rollback_and_reboot();
    }
}

// 64 hex digits -> 32 bytes.
static bool parse_sha256(const char *hex, uint8_t out[32])
{
    return hex && strlen(hex) == 64 && util_parse_hex(hex, out, 32) == 32;
}

// SHA-256 of the first len bytes of part (as written to flash) compared with want. buf: CHUNK bytes.
static bool partition_sha256_matches(const esp_partition_t *part, size_t len, const uint8_t want[32], char *buf)
{
    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    mbedtls_sha256_starts(&ctx, 0);
    bool ok = true;
    for (size_t off = 0; off < len && ok; off += CHUNK) {
        size_t n = MIN(CHUNK, len - off);
        ok = esp_partition_read(part, off, buf, n) == ESP_OK;
        if (ok)
            mbedtls_sha256_update(&ctx, (const unsigned char *)buf, n);
    }
    uint8_t got[32];
    mbedtls_sha256_finish(&ctx, got);
    mbedtls_sha256_free(&ctx);
    return ok && memcmp(got, want, sizeof got) == 0;
}

// Receive exactly `want` bytes (or until the body ends). Returns the byte count, or -1 on error.
static int recv_full(httpd_req_t *req, char *buf, int want)
{
    int got = 0, timeouts = 0;
    while (got < want) {
        int n = httpd_req_recv(req, buf + got, want - got);
        if (n == HTTPD_SOCK_ERR_TIMEOUT) {
            if (++timeouts > 3)
                return -1;
            continue;
        }
        if (n <= 0)
            return -1;
        got += n;
    }
    return got;
}

static esp_err_t ota_upload_post(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    int total = req->content_len;
    const esp_partition_t *part = esp_ota_get_next_update_partition(NULL);
    if (!part)
        return web_send_error(req, "500 Internal Server Error", "no OTA partition");
    if (total <= 0)
        return web_send_error(req, "411 Length Required", "send the image as the request body");
    if (total > part->size)
        return web_send_error(req, "413 Payload Too Large", "image larger than the OTA slot");

    char q[160] = {0}, force[4] = {0}, sha_hex[72] = {0};
    bool have_q = httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK;
    bool skip_check = have_q && httpd_query_key_value(q, "force", force, sizeof force) == ESP_OK && force[0] == '1';
    if (!(have_q && httpd_query_key_value(q, "sha256", sha_hex, sizeof sha_hex) == ESP_OK) &&
        httpd_req_get_hdr_value_str(req, "X-SHA256", sha_hex, sizeof sha_hex) != ESP_OK)
        sha_hex[0] = 0;
    uint8_t sha[32];
    bool check_sha = sha_hex[0] != 0;
    if (check_sha && !parse_sha256(sha_hex, sha))
        return web_send_error(req, "400 Bad Request", "sha256 must be 64 hex digits");

    if (!busy_take())
        return web_send_error(req, "409 Conflict", "an update is already in progress");
    char *buf = malloc(CHUNK);
    if (!buf) {
        s_busy = false;
        return web_send_error(req, "503 Service Unavailable", "out of memory");
    }
    set_status("receiving image into %s", part->label);

    esp_ota_handle_t h = 0;
    bool begun = false;
    const char *fail = NULL;
    char new_ver[32] = "?";
    int received = 0;
    int64_t t0 = esp_timer_get_time();

    while (received < total) {
        int n = recv_full(req, buf, MIN(CHUNK, total - received));
        if (n < 0) {
            fail = "upload interrupted";
            break;
        }
        if (!begun) {
            // First block: check this really is an ESP32 app image, and that it is a blegw build.
            const size_t desc_off = sizeof(esp_image_header_t) + sizeof(esp_image_segment_header_t);
            if (n < (int)(desc_off + sizeof(esp_app_desc_t)) || (uint8_t)buf[0] != ESP_IMAGE_HEADER_MAGIC) {
                fail = "not an ESP32 firmware image";
                break;
            }
            const esp_app_desc_t *d = (const esp_app_desc_t *)(buf + desc_off);
            const esp_app_desc_t *me = esp_app_get_description();
            if (d->magic_word != ESP_APP_DESC_MAGIC_WORD) {
                fail = "image has no app descriptor";
                break;
            }
            if (!skip_check && strncmp(d->project_name, me->project_name, sizeof d->project_name) != 0) {
                fail = "image is not a blegw build (add ?force=1 to override)";
                break;
            }
            // The descriptor's strings come from the uploaded file: don't assume they're terminated.
            snprintf(new_ver, sizeof new_ver, "%.*s", (int)sizeof d->version, d->version);
            if (esp_ota_begin(part, OTA_WITH_SEQUENTIAL_WRITES, &h) != ESP_OK) {
                fail = "esp_ota_begin failed";
                break;
            }
            begun = true;
            ESP_LOGI(TAG, "receiving %.*s v%s, %d bytes", (int)sizeof d->project_name, d->project_name, new_ver, total);
        }
        if (esp_ota_write(h, buf, n) != ESP_OK) {
            fail = "flash write failed";
            break;
        }
        received += n;
    }

    if (!fail && begun) {
        esp_err_t err = esp_ota_end(h);
        begun = false;
        if (err == ESP_ERR_OTA_VALIDATE_FAILED)
            fail = "image failed validation (corrupt?)";
        else if (err != ESP_OK)
            fail = "esp_ota_end failed";
        else if (check_sha && !partition_sha256_matches(part, total, sha, buf))
            fail = "sha256 mismatch: image not installed";
        else if (esp_ota_set_boot_partition(part) != ESP_OK)
            fail = "could not set boot partition";
    }
    if (begun)
        esp_ota_abort(h);
    free(buf);
    s_busy = false;

    if (fail) {
        set_status("upload failed: %s", fail);
        return web_send_error(req, "400 Bad Request", fail);
    }
    cJSON *j = cJSON_CreateObject();
    cJSON_AddBoolToObject(j, "ok", true);
    cJSON_AddStringToObject(j, "version", new_ver);
    cJSON_AddStringToObject(j, "partition", part->label);
    cJSON_AddNumberToObject(j, "bytes", total);
    cJSON_AddNumberToObject(j, "ms", (double)((esp_timer_get_time() - t0) / 1000));
    cJSON_AddBoolToObject(j, "sha256_verified", check_sha);
    cJSON_AddBoolToObject(j, "rebooting", true);
    char *json = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    set_status(check_sha ? "installed v%s (sha256 verified), rebooting" : "installed v%s, rebooting", new_ver);
    web_send_json(req, "200 OK", json ? json : "{\"ok\":true,\"rebooting\":true}");
    cJSON_free(json);
    node_restart_later(1000);
    return ESP_OK;
}

typedef struct {
    char *url;
    bool check_sha;
    uint8_t sha[32];
} url_job_t;

static void ota_url_task(void *arg)
{
    url_job_t *job = arg;
    char shown[128];
    util_redact_url(shown, sizeof shown, job->url);
    esp_http_client_config_t http = {
        .url = job->url,
        .timeout_ms = 20000,
        .keep_alive_enable = true,
        .crt_bundle_attach = esp_crt_bundle_attach,   // lets https:// URLs with public certs work too
    };
    esp_https_ota_config_t cfg = {.http_config = &http};
    set_status("downloading %s", shown);
    const char *fail = NULL;
    esp_https_ota_handle_t h = NULL;
    esp_err_t err = esp_https_ota_begin(&cfg, &h);
    if (err == ESP_OK) {
        while ((err = esp_https_ota_perform(h)) == ESP_ERR_HTTPS_OTA_IN_PROGRESS)
            ;
        if (err == ESP_OK && !esp_https_ota_is_complete_data_received(h))
            fail = "incomplete download";
        if (err == ESP_OK && !fail && job->check_sha) {
            const esp_partition_t *part = esp_ota_get_next_update_partition(NULL);
            int len = esp_https_ota_get_image_len_read(h);
            char *buf = malloc(CHUNK);
            if (!buf || !part || len <= 0)
                fail = "could not check sha256";
            else if (!partition_sha256_matches(part, (size_t)len, job->sha, buf))
                fail = "sha256 mismatch, image not installed";
            free(buf);
        }
        if (err == ESP_OK && !fail)
            err = esp_https_ota_finish(h);            // validates the image and sets the boot partition
        else
            esp_https_ota_abort(h);
    }
    if (fail)
        set_status("download failed: %s", fail);
    else if (err != ESP_OK)
        set_status("download failed: %s", esp_err_to_name(err));
    else {
        set_status("%s", job->check_sha ? "download installed (sha256 verified), rebooting"
                                        : "download installed, rebooting");
        node_restart_later(500);
    }
    free(job->url);
    free(job);
    s_busy = false;
    vTaskDelete(NULL);
}

esp_err_t ota_start_url(const char *u, const char *sha256)
{
    if (!u || (strncmp(u, "http://", 7) != 0 && strncmp(u, "https://", 8) != 0))
        return ESP_ERR_INVALID_ARG;
    url_job_t *job = calloc(1, sizeof *job);
    if (!job)
        return ESP_ERR_NO_MEM;
    if (sha256 && sha256[0]) {
        if (!parse_sha256(sha256, job->sha)) {
            free(job);
            return ESP_ERR_INVALID_ARG;
        }
        job->check_sha = true;
    }
    job->url = strdup(u);
    if (!job->url) {
        free(job);
        return ESP_ERR_NO_MEM;
    }
    if (!busy_take()) {
        free(job->url);
        free(job);
        return ESP_ERR_INVALID_STATE;
    }
    if (xTaskCreate(ota_url_task, "ota_url", 8192, job, 5, NULL) != pdPASS) {
        free(job->url);
        free(job);
        s_busy = false;
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}

static esp_err_t ota_url_post(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    char body[512];
    if (web_read_body(req, body, sizeof body, "expected JSON {\"url\":\"...\",\"sha256\":\"<optional hex>\"}") < 0)
        return ESP_OK;
    cJSON *j = cJSON_Parse(body);
    const cJSON *u = cJSON_GetObjectItem(j, "url"), *sha = cJSON_GetObjectItem(j, "sha256");
    esp_err_t err = ESP_ERR_INVALID_ARG;
    if (cJSON_IsString(u) && (!sha || cJSON_IsString(sha)))
        err = ota_start_url(u->valuestring, sha ? sha->valuestring : NULL);
    cJSON_Delete(j);
    if (err == ESP_ERR_INVALID_STATE)
        return web_send_error(req, "409 Conflict", "an update is already in progress");
    if (err == ESP_ERR_INVALID_ARG)
        return web_send_error(req, "400 Bad Request", "missing or invalid \"url\" (http:// or https://) or \"sha256\" (64 hex digits)");
    if (err != ESP_OK)
        return web_send_error(req, "503 Service Unavailable", "could not start the download task");
    return web_send_json(req, "202 Accepted", "{\"ok\":true,\"status\":\"downloading\"}");
}

static esp_err_t ota_get(httpd_req_t *req)
{
    if (!auth_check(req))
        return ESP_OK;
    const esp_partition_t *run = esp_ota_get_running_partition();
    const esp_partition_t *next = esp_ota_get_next_update_partition(NULL);
    const esp_partition_t *boot = esp_ota_get_boot_partition();
    esp_app_desc_t other = {0};
    bool have_other = next && esp_ota_get_partition_description(next, &other) == ESP_OK;
    other.version[sizeof other.version - 1] = 0;     // comes from whatever image is in that slot
    cJSON *j = cJSON_CreateObject();
    cJSON_AddStringToObject(j, "running", run->label);
    cJSON_AddStringToObject(j, "boot", boot ? boot->label : "?");
    cJSON_AddStringToObject(j, "next", next ? next->label : "?");
    cJSON_AddNumberToObject(j, "slot_size", next ? next->size : 0);
    cJSON_AddBoolToObject(j, "pending_verify", ota_pending_verify());
    cJSON_AddBoolToObject(j, "busy", s_busy);
    cJSON_AddStringToObject(j, "status", s_status);
    if (have_other)
        cJSON_AddStringToObject(j, "other_slot_version", other.version);
    else
        cJSON_AddNullToObject(j, "other_slot_version");
    char *json = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    if (!json)
        return web_send_error(req, "503 Service Unavailable", "out of memory");
    esp_err_t r = web_send_json(req, "200 OK", json);
    cJSON_free(json);
    return r;
}

esp_err_t ota_register_handlers(httpd_handle_t srv)
{
    const httpd_uri_t uris[] = {
        {.uri = "/api/v1/ota", .method = HTTP_POST, .handler = ota_upload_post},
        {.uri = "/api/v1/ota/url", .method = HTTP_POST, .handler = ota_url_post},
        {.uri = "/api/v1/ota", .method = HTTP_GET, .handler = ota_get},
    };
    for (size_t i = 0; i < sizeof uris / sizeof uris[0]; i++)
        ESP_ERROR_CHECK(httpd_register_uri_handler(srv, &uris[i]));
    return ESP_OK;
}
