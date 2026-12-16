// Access control for the node's HTTP API.
//
// A node starts "unclaimed": the API is open so the server can adopt it. Adoption
// (POST /api/v1/claim) stores the SHA-256 of a random access token in NVS ("auth"/"tok"); from then on
// every /api/v1 call except GET /api/v1/info needs "Authorization: Bearer <token>". The token itself is
// never stored on the node, only its hash.
//
// An unclaimed node accepts a claim only during the first CLAIM_WINDOW_S after boot, so a node left
// unadopted can't be taken over later by anyone on the network: power-cycle it to reopen the window.
// An adopted node can always be re-keyed by a claim that carries its current token.
//
// Recovery: hold the BOOT button (GPIO0; GPIO9 on a C3) for 10 s. That forgets the token and the MQTT credentials and
// reboots; the node is then unclaimed again and can be re-adopted. Wi-Fi settings are kept.

#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "mbedtls/sha256.h"
#include "nvs.h"
#include "config.h"
#include "node.h"

static const char *TAG = "auth";

#define RESET_GPIO      ((gpio_num_t)BOOT_BTN_GPIO)
#define RESET_HOLD_MS   10000
#define CLAIM_WINDOW_S  (30 * 60)

static uint8_t s_hash[32];
static bool s_claimed;

static void hash_token(const char *tok, uint8_t out[32])
{
    mbedtls_sha256((const unsigned char *)tok, strlen(tok), out, 0);
}

bool auth_claimed(void) { return s_claimed; }

bool auth_claim_open(void)
{
    return s_claimed || esp_timer_get_time() < (int64_t)CLAIM_WINDOW_S * 1000000;
}

bool auth_token_valid(const char *tok)
{
    size_t n = tok ? strlen(tok) : 0;
    if (n < AUTH_TOKEN_MIN || n > AUTH_TOKEN_MAX)
        return false;
    for (size_t i = 0; i < n; i++)
        if (tok[i] <= ' ' || tok[i] > '~')
            return false;
    return true;
}

static bool token_matches(const char *tok)
{
    if (!auth_token_valid(tok))
        return false;
    uint8_t h[32];
    hash_token(tok, h);
    uint8_t diff = 0;
    for (int i = 0; i < 32; i++)       // constant time
        diff |= h[i] ^ s_hash[i];
    return diff == 0;
}

bool auth_ok(httpd_req_t *req)
{
    if (!s_claimed)
        return true;
    char hdr[AUTH_TOKEN_MAX + 16];
    size_t len = httpd_req_get_hdr_value_len(req, "Authorization");
    if (len == 0 || len >= sizeof hdr || httpd_req_get_hdr_value_str(req, "Authorization", hdr, sizeof hdr) != ESP_OK)
        return false;
    if (strncasecmp(hdr, "Bearer ", 7) != 0)
        return false;
    return token_matches(hdr + 7);
}

bool auth_check(httpd_req_t *req)
{
    if (auth_ok(req))
        return true;
    httpd_resp_set_hdr(req, "WWW-Authenticate", "Bearer realm=\"blegw\"");
    web_send_error(req, "401 Unauthorized", "this node is adopted: send its access token (Authorization: Bearer ...)");
    return false;
}

esp_err_t auth_set_token(const char *tok)
{
    if (!auth_token_valid(tok))
        return ESP_ERR_INVALID_ARG;
    uint8_t h[32];
    hash_token(tok, h);
    nvs_handle_t nh;
    esp_err_t err = nvs_open("auth", NVS_READWRITE, &nh);
    if (err != ESP_OK)
        return err;
    err = nvs_set_blob(nh, "tok", h, sizeof h);
    if (err == ESP_OK)
        err = nvs_commit(nh);
    nvs_close(nh);
    if (err == ESP_OK) {
        memcpy(s_hash, h, sizeof h);
        s_claimed = true;
        ESP_LOGI(TAG, "access token set: the API now requires it");
    }
    return err;
}

static void factory_reset(void)
{
    ESP_LOGW(TAG, "BOOT held for %d s: forgetting the access token and MQTT credentials", RESET_HOLD_MS / 1000);
    nvs_handle_t nh;
    if (nvs_open("auth", NVS_READWRITE, &nh) == ESP_OK) {
        nvs_erase_all(nh);
        nvs_commit(nh);
        nvs_close(nh);
    }
    char err[96];
    cfg_apply_json("{\"mqtt\":{\"user\":\"\",\"pass\":\"\"}}", false, NULL, err, sizeof err);
    node_restart_later(200);
}

static void button_task(void *arg)
{
    int held_ms = 0;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(100));
        if (gpio_get_level(RESET_GPIO) == 0) {
            held_ms += 100;
            if (held_ms == 2000)
                ESP_LOGW(TAG, "BOOT button held: keep holding for a factory reset of the access token");
            if (held_ms == RESET_HOLD_MS) {
                factory_reset();
                vTaskDelete(NULL);
            }
        } else {
            held_ms = 0;
        }
    }
}

esp_err_t auth_init(void)
{
    nvs_handle_t nh;
    if (nvs_open("auth", NVS_READONLY, &nh) == ESP_OK) {
        size_t len = sizeof s_hash;
        s_claimed = nvs_get_blob(nh, "tok", s_hash, &len) == ESP_OK && len == sizeof s_hash;
        nvs_close(nh);
    }
    ESP_LOGI(TAG, "%s", s_claimed ? "adopted: API requires the access token" : "not adopted: API open until claimed");

    const gpio_config_t io = {
        .pin_bit_mask = 1ULL << RESET_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
    };
    gpio_config(&io);
    if (xTaskCreate(button_task, "reset_btn", 3072, NULL, 2, NULL) != pdPASS)
        ESP_LOGW(TAG, "no memory for the reset button task");
    return ESP_OK;
}
