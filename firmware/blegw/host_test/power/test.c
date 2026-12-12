// Host test of power.c's mode logic: simulated voltages, clock, MQTT and deep sleep. See run.sh.
#include <setjmp.h>
#include <string.h>
#include "stubs.h"
#include "config.h"
#include "node.h"

static node_cfg_t cfg;
static int64_t now_us;
static float batt_in = 4.0f, panel_in = 6.0f;   // volts at the terminals
static esp_reset_reason_t reset = ESP_RST_POWERON;
static bool mqtt_up = true, ap = false, gatt = false, ota_pending = false;
static uint32_t mqtt_up_s = 100;
static jmp_buf slept;
static uint64_t sleep_us;
static int sleeps, sleep_notices;
static char last_notice[300];

const node_cfg_t *cfg_get(void) { return &cfg; }
void cfg_snapshot(node_cfg_t *out) { *out = cfg; }
esp_err_t adc_oneshot_new_unit(const adc_oneshot_unit_init_cfg_t *c, adc_oneshot_unit_handle_t *h) { *h = (void *)1; return 0; }
esp_err_t adc_cali_create_scheme_line_fitting(const adc_cali_line_fitting_config_t *c, adc_cali_handle_t *h) { *h = (void *)1; return 0; }
esp_err_t adc_oneshot_io_to_channel(int gpio, adc_unit_t *u, adc_channel_t *ch) { *u = 0; *ch = gpio; return 0; }
esp_err_t adc_oneshot_config_channel(adc_oneshot_unit_handle_t h, adc_channel_t c, const adc_oneshot_chan_cfg_t *cc) { return 0; }
// "raw" is millivolts at the pin; the calibration passes it through.
esp_err_t adc_oneshot_read(adc_oneshot_unit_handle_t h, adc_channel_t ch, int *raw)
{
    float v = ch == cfg.power.batt_pin ? batt_in / cfg.power.batt_ratio : panel_in / cfg.power.panel_ratio;
    *raw = (int)(v * 1000 + 0.5f);
    return 0;
}
esp_err_t adc_cali_raw_to_voltage(adc_cali_handle_t h, int raw, int *mv) { *mv = raw; return 0; }
esp_reset_reason_t esp_reset_reason(void) { return reset; }
int64_t esp_timer_get_time(void) { return now_us; }
esp_err_t esp_wifi_stop(void) { return 0; }
esp_err_t esp_sleep_enable_timer_wakeup(uint64_t us) { sleep_us = us; return 0; }
void esp_deep_sleep_start(void) { sleeps++; longjmp(slept, 1); }
void vTaskDelay(int ms) { now_us += (int64_t)ms * 1000; }
int xTaskCreate(void (*f)(void *), const char *n, int s, void *a, int p, void *h) { return 1; }
int64_t node_epoch_ms(void) { return 1796400000000LL + now_us / 1000; }
bool ota_pending_verify(void) { return ota_pending; }
bool ota_busy(void) { return false; }
bool gatt_active(void) { return gatt; }
void wifi_mgr_get_info(wifi_info_t *w) { memset(w, 0, sizeof *w); w->ap_active = ap; }
bool mqtt_link_connected(void) { return mqtt_up; }
void mqtt_link_get_info(mqtt_info_t *m) { memset(m, 0, sizeof *m); m->connected_s = mqtt_up_s; }
void mqtt_link_sleep(const char *j, int n, uint32_t w) { sleep_notices++; snprintf(last_notice, sizeof last_notice, "%s", j); }
void ble_scan_pause(void) {}

#include POWER_C

// Run the power task's loop (the real power_step) for `secs` simulated seconds, or until it sleeps.
// Returns true if it went to sleep.
static pmode_t task_mode;
static bool run(int secs)
{
    if (setjmp(slept))
        return true;
    int64_t end = now_us + (int64_t)secs * 1000000;
    while (now_us < end) {
        power_step(&task_mode);
        vTaskDelay(POLL_MS);
    }
    return false;
}

// A boot of the given kind: clock and RAM state restart (RTC state survives), power_early runs.
static bool boot(esp_reset_reason_t why)
{
    reset = why;
    now_us = 0;
    s_dark_since_us = -1;
    s_stay_until_us = 0;
    s_mode = MODE_OFF;
    s_hold = "";
    s_reconfig = false;
    task_mode = why == ESP_RST_DEEPSLEEP ? (pmode_t)r_mode : MODE_FULL;
    if (setjmp(slept))
        return true;            // power_early slept (critical battery)
    power_early();
    return false;
}

static int fails;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); fails++; } } while (0)

static void defaults(void)
{
    memset(&cfg, 0, sizeof cfg);
    power_cfg_t *p = &cfg.power;
    p->batt_ratio = 2.0f; p->panel_ratio = 4.03f; p->dark_v = 1.0f; p->light_v = 3.0f;
    p->low_v = 3.45f; p->ok_v = 3.70f; p->crit_v = 3.30f;
    p->night_wake_min = 15; p->survival_wake_min = 60; p->awake_s = 40;
    p->eco = false; p->eco_wake_min = 5; p->eco_full_v = 4.15f; p->eco_full_panel_v = 6.0f;
    strcpy(cfg.mqtt_uri, "mqtt://x");
}

int main(void)
{
    char js[256];

    printf("1. defaults (nothing fitted): mode off, never sleeps\n");
    defaults();
    panel_in = 0; batt_in = 3.0f;
    boot(ESP_RST_POWERON);
    CHECK(!run(3600));
    power_json(js, sizeof js);
    CHECK(strcmp(js, "{\"mode\":\"off\"}") == 0);

    printf("2. pins fitted, sleep off: reports voltages, never sleeps at night\n");
    cfg.power.batt_pin = 35; cfg.power.panel_pin = 34;
    batt_in = 3.95f; panel_in = 0.2f;
    boot(ESP_RST_POWERON);
    CHECK(!run(3600));
    power_json(js, sizeof js);
    printf("   %s\n", js);
    CHECK(strstr(js, "\"mode\":\"night\"") && strstr(js, "\"hold\":\"sleep_disabled\"") && strstr(js, "\"batt_v\":3.95"));

    printf("3. sleep on, dark after a real boot: holds 10 min, then sleeps 15 min\n");
    cfg.power.sleep = true;
    boot(ESP_RST_POWERON);
    CHECK(!run(590));
    CHECK(strcmp((const char *)s_hold, "boot") == 0);
    CHECK(run(60));
    CHECK(sleep_us == 15 * 60 * 1000000ULL && sleep_notices == 1);
    printf("   notice: %s\n", last_notice);
    CHECK(strstr(last_notice, "\"state\":\"sleeping\"") && strstr(last_notice, "\"mode\":\"night\""));

    printf("4. night wake, still dark: up ~40 s, sleeps for the rest of the 15 min\n");
    boot(ESP_RST_DEEPSLEEP);
    CHECK(r_wakes == 1);
    CHECK(run(120));
    printf("   awake until %lld s, sleep %llu s\n", (long long)(now_us / 1000000), (unsigned long long)(sleep_us / 1000000));
    CHECK(now_us / 1000000 >= 40 && now_us / 1000000 <= 50);
    CHECK(sleep_us / 1000000 + now_us / 1000000 >= 895 && sleep_us / 1000000 + now_us / 1000000 <= 905);

    printf("5. night wake, broker down: gives up and sleeps after 2 min\n");
    mqtt_up = false;
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(300));
    CHECK(now_us / 1000000 >= 120 && now_us / 1000000 <= 130);
    mqtt_up = true;

    printf("6. dawn: wake with panel at 2 V (between thresholds) stays night; 3.5 V goes full\n");
    panel_in = 2.0f;
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(120));
    panel_in = 3.5f;
    boot(ESP_RST_DEEPSLEEP);
    CHECK(!run(7200));
    CHECK(s_mode == MODE_FULL);

    printf("7. passing shadow: dark 3 min during the day doesn't sleep; dark 6 min does\n");
    panel_in = 0.5f;
    CHECK(!run(180));
    panel_in = 5.0f;
    CHECK(!run(60));
    panel_in = 0.5f;
    CHECK(run(400));
    CHECK(sleep_us == 900 * 1000000ULL);

    printf("8. stay_awake holds a night node; cancelling lets it sleep\n");
    boot(ESP_RST_DEEPSLEEP);
    power_stay_awake(30);
    CHECK(!run(25 * 60));
    CHECK(strcmp((const char *)s_hold, "stay_awake") == 0);
    power_stay_awake(0);
    CHECK(run(30));

    printf("9. gatt, setup AP and pending OTA each hold sleep\n");
    boot(ESP_RST_DEEPSLEEP);
    gatt = true;  CHECK(!run(120)); CHECK(strcmp((const char *)s_hold, "gatt") == 0); gatt = false;
    ap = true;    CHECK(!run(30));  CHECK(strcmp((const char *)s_hold, "setup_ap") == 0); ap = false;
    ota_pending = true; CHECK(!run(30)); CHECK(strcmp((const char *)s_hold, "ota") == 0); ota_pending = false;
    CHECK(run(30));

    printf("10. battery low in daylight: survival, 60 min; recovers only above ok_v\n");
    panel_in = 6.0f; batt_in = 3.40f;
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(120));
    CHECK(strstr(last_notice, "survival") && sleep_us / 1000000 + now_us / 1000000 >= 3595);
    batt_in = 3.60f;            // above low_v, below ok_v: still survival
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(120));
    CHECK(strstr(last_notice, "survival"));
    batt_in = 3.80f;
    boot(ESP_RST_DEEPSLEEP);
    CHECK(!run(1800));
    CHECK(s_mode == MODE_FULL);

    printf("11. critical battery on a sleep wake: straight back to sleep, no radio; a power-on still comes up\n");
    batt_in = 3.20f;
    int notices = sleep_notices;
    CHECK(boot(ESP_RST_DEEPSLEEP));
    CHECK(sleep_notices == notices && now_us == 0 && sleep_us == 3600 * 1000000ULL);
    CHECK(!boot(ESP_RST_POWERON));
    CHECK(!boot(ESP_RST_SW));                       // OTA / remote reboot: always reachable
    CHECK(boot(ESP_RST_BROWNOUT));                  // low cell sagged the rail: don't bring Wi-Fi up again
    CHECK(boot(ESP_RST_WDT));                       // some boards report power-on / EN as this
    CHECK(boot(ESP_RST_TASK_WDT));
    cfg.power.sleep = false;
    CHECK(!boot(ESP_RST_BROWNOUT));                 // sleep disabled: never
    cfg.power.sleep = true;
    batt_in = 3.40f;
    CHECK(!boot(ESP_RST_BROWNOUT));                 // above crit_v: comes up

    printf("12. battery divider disconnected (reads 0 V): no survival sleep on that\n");
    batt_in = 0.0f; panel_in = 6.0f;
    boot(ESP_RST_DEEPSLEEP);
    CHECK(!run(1800));
    CHECK(s_mode == MODE_FULL);

    printf("13. eco: day on battery sleeps between 5-min check-ins; full while charged and lit\n");
    cfg.power.eco = true;
    panel_in = 6.0f; batt_in = 3.95f;
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(120));
    CHECK(strstr(last_notice, "\"mode\":\"eco\""));
    printf("   awake until %lld s, sleep %llu s\n", (long long)(now_us / 1000000), (unsigned long long)(sleep_us / 1000000));
    CHECK(now_us / 1000000 >= 40 && now_us / 1000000 <= 50);
    CHECK(sleep_us / 1000000 + now_us / 1000000 >= 295 && sleep_us / 1000000 + now_us / 1000000 <= 305);
    boot(ESP_RST_POWERON);                          // a real boot still holds 10 min first
    CHECK(!run(590));
    CHECK(s_mode == MODE_ECO && strcmp((const char *)s_hold, "boot") == 0);
    CHECK(run(60));
    CHECK(sleep_us == 300 * 1000000ULL);
    batt_in = 4.18f; panel_in = 4.9f;               // charged, panel lit but weak (below 6 V): stays eco
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(120));
    CHECK(strstr(last_notice, "\"mode\":\"eco\""));
    panel_in = 7.0f;                                // charged and strong sun: full, spare power used
    boot(ESP_RST_DEEPSLEEP);
    CHECK(!run(1800));
    CHECK(s_mode == MODE_FULL);
    batt_in = 4.08f; panel_in = 5.7f;               // inside both hystereses (0.1 V, 0.5 V): stays full
    CHECK(!run(600));
    CHECK(s_mode == MODE_FULL);
    panel_in = 5.4f;                                // panel below 5.5 V: back to eco
    CHECK(run(120));
    CHECK(strstr(last_notice, "\"mode\":\"eco\""));
    panel_in = 7.0f; batt_in = 4.18f;
    boot(ESP_RST_DEEPSLEEP);
    CHECK(!run(600));
    CHECK(s_mode == MODE_FULL);
    batt_in = 4.08f;
    batt_in = 4.03f;                                // below it: back to eco
    CHECK(run(120));
    CHECK(strstr(last_notice, "\"mode\":\"eco\""));
    batt_in = 4.18f; panel_in = 2.0f;               // charged but panel weak (below light_v): eco
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(120));
    CHECK(strstr(last_notice, "\"mode\":\"eco\""));
    cfg.power.eco_full_v = 0.0f;                    // 0 = never full
    panel_in = 6.0f;
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(120));
    CHECK(strstr(last_notice, "\"mode\":\"eco\""));
    cfg.power.eco_full_v = 4.15f;
    batt_in = 3.95f; panel_in = 0.5f;               // eco wake at dusk: night straight away (no 5-min confirm)
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(120));
    CHECK(strstr(last_notice, "\"mode\":\"night\"") && sleep_us / 1000000 + now_us / 1000000 >= 895);
    panel_in = 6.0f; batt_in = 3.40f;               // survival still wins over eco
    boot(ESP_RST_DEEPSLEEP);
    CHECK(run(120));
    CHECK(strstr(last_notice, "survival"));
    batt_in = 0.0f;                                 // no battery reading: eco can't apply, full
    boot(ESP_RST_DEEPSLEEP);
    CHECK(!run(1800));
    CHECK(s_mode == MODE_FULL);
    cfg.power.eco = false;

    (void)TAG;
    printf(fails ? "\n%d FAILED\n" : "\nall passed\n", fails);
    return fails != 0;
}
