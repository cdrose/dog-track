// Solar/battery power management for a node that runs off a solar panel and a battery.
//
// Two ADC1 inputs through resistor dividers: battery voltage and panel voltage. Four modes:
//
//   full      panel producing (or no panel input fitted): scan and report as normal, never sleep
//   eco       instead of full when power.eco is set: deep sleep, waking every eco_wake_min for awake_s
//             to scan and report, so nearly all of the panel's output goes into the battery. While the
//             panel is above eco_full_panel_v (strong sun) and the battery is at least eco_full_v
//             (charged, so spare power would be wasted) the node runs full instead, until the battery
//             drops 0.1 V or the panel 0.5 V below those.
//   night     panel dark: deep sleep, waking every night_wake_min for awake_s to scan and report
//   survival  battery below low_v (day or night) until it is back above ok_v: deep sleep, waking
//             every survival_wake_min. Below crit_v at boot the node goes straight back to sleep
//             before Wi-Fi or Bluetooth start.
//
// A wake from deep sleep is an ordinary boot (reset reason "deep_sleep"): Wi-Fi, MQTT and the BLE
// scan all start again. Before sleeping the node publishes a retained status
// {"state":"sleeping","until":<epoch ms>,...} and disconnects cleanly, so the broker does not send
// the "offline" last will.
//
// Everything is off by default (no pins configured): the node behaves exactly as before. With pins
// set but power.sleep false the node only reports the voltages ("monitor only"), which is the way
// to check the wiring and calibration before letting it sleep.
//
// Sleep is held off while: sleep is disabled, the node booted for any reason other than a deep-
// sleep wake less than BOOT_HOLD_S ago (time to set it up or reflash it), a stay_awake request is
// running, an OTA is downloading or waiting to be confirmed, a GATT session is running, the Wi-Fi
// setup access point is up, or the node has not yet been awake awake_s and reported.

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "esp_adc/adc_cali.h"
#include "esp_adc/adc_cali_scheme.h"
#include "esp_adc/adc_oneshot.h"
#include "esp_attr.h"
#include "esp_log.h"
#include "esp_sleep.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "config.h"
#include "node.h"
#include "blegw_util.h"

typedef struct {
    const char *mode;          // "off" (nothing fitted), "full", "eco", "night", "survival"
    const char *hold;          // why it isn't sleeping although the mode says so ("" = not held)
    bool sleep;                // deep sleep allowed by config
    float batt_v, panel_v;     // NAN when not fitted
    uint32_t wakes, slept_s;   // since the last real (non-sleep) boot
    uint32_t stay_awake_s;     // left on a stay_awake request
} power_info_t;

static const char *TAG = "power";

#define POLL_MS          10000      // voltage readings
#define SAMPLES          16         // averaged per reading
#define BOOT_HOLD_S      600        // after power-on / reset / OTA: stay up 10 min whatever the voltages
#define DARK_CONFIRM_S   300        // panel must stay dark this long before the first night sleep
#define REPORT_MAX_S     120        // night wake with no broker: give up and sleep after this long
#define REPORTED_S       15         // ... otherwise sleep once MQTT has been up this long
#define STAY_AWAKE_MAX   720        // minutes
#define MIN_SLEEP_S      60
#define ECO_FULL_HYST_V  0.10f      // leave full (back to eco) this far below eco_full_v ...
#define ECO_PANEL_HYST_V 0.50f      // ... or this far below eco_full_panel_v
#define SLEEP_NOTICE_WAIT_MS 6000   // longest wait for the broker to acknowledge the sleep notice

typedef enum { MODE_OFF = 0, MODE_FULL, MODE_NIGHT, MODE_SURVIVAL, MODE_ECO } pmode_t;

// Kept across deep sleep (reset to zero by any other kind of boot).
RTC_DATA_ATTR static uint32_t r_wakes;          // deep-sleep wakes since the last real boot
RTC_DATA_ATTR static uint32_t r_slept_s;        // total time asleep since the last real boot
RTC_DATA_ATTR static uint8_t r_mode;            // mode we went to sleep in

static power_cfg_t s_p;                         // copy of the power config (load_cfg)
static bool s_broker;                           // a broker is configured
static adc_oneshot_unit_handle_t s_adc;
static SemaphoreHandle_t s_adc_lock;        // the oneshot driver is not thread-safe per unit; also guards s_p
static adc_cali_handle_t s_cali;
static adc_channel_t s_batt_ch, s_panel_ch;
static bool s_batt_ok, s_panel_ok;              // channel configured
static volatile bool s_reconfig;
static volatile float s_batt_v = NAN, s_panel_v = NAN;
static volatile pmode_t s_mode = MODE_OFF;
static volatile const char *s_hold = "";
static volatile int64_t s_stay_until_us;
static int64_t s_dark_since_us = -1;
static bool s_woke;                             // this boot is a deep-sleep wake
static bool s_cycle;                            // ... and still on that sleep cycle (not been in full mode since)

static const char *mode_str(pmode_t m)
{
    switch (m) {
    case MODE_FULL:     return "full";
    case MODE_NIGHT:    return "night";
    case MODE_SURVIVAL: return "survival";
    case MODE_ECO:      return "eco";
    default:            return "off";
    }
}

// ---- ADC -----------------------------------------------------------------------------

static bool channel_setup(uint8_t gpio, adc_channel_t *ch)
{
    if (!gpio || !s_adc)
        return false;
    adc_unit_t unit;
    if (adc_oneshot_io_to_channel(gpio, &unit, ch) != ESP_OK || unit != ADC_UNIT_1) {
        ESP_LOGE(TAG, "GPIO%u is not an ADC1 pin", gpio);
        return false;
    }
    // 12 dB: about 0.15-2.45 V at the pin, the range the line-fitting calibration covers.
    const adc_oneshot_chan_cfg_t cc = {.atten = ADC_ATTEN_DB_12, .bitwidth = ADC_BITWIDTH_DEFAULT};
    return adc_oneshot_config_channel(s_adc, *ch, &cc) == ESP_OK;
}

static bool adc_unit_init(void)
{
    if (s_adc)
        return true;
    const adc_oneshot_unit_init_cfg_t uc = {.unit_id = ADC_UNIT_1};
    if (adc_oneshot_new_unit(&uc, &s_adc) != ESP_OK) {
        ESP_LOGE(TAG, "ADC1 init failed");
        s_adc = NULL;
        return false;
    }
#if ADC_CALI_SCHEME_CURVE_FITTING_SUPPORTED      // C3
    const adc_cali_curve_fitting_config_t cc = {
        .unit_id = ADC_UNIT_1, .atten = ADC_ATTEN_DB_12, .bitwidth = ADC_BITWIDTH_DEFAULT};
    esp_err_t err = adc_cali_create_scheme_curve_fitting(&cc, &s_cali);
#else                                            // classic ESP32
    const adc_cali_line_fitting_config_t lc = {
        .unit_id = ADC_UNIT_1, .atten = ADC_ATTEN_DB_12, .bitwidth = ADC_BITWIDTH_DEFAULT,
        .default_vref = 1100};   // early chips (e.g. ESP32 rev 1.0) have no Vref in eFuse
    esp_err_t err = adc_cali_create_scheme_line_fitting(&lc, &s_cali);
#endif
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "no ADC calibration: voltages will be rough");
        s_cali = NULL;
    }
    return true;
}

static void lock(void)
{
    if (s_adc_lock)
        xSemaphoreTake(s_adc_lock, portMAX_DELAY);
}

static void unlock(void)
{
    if (s_adc_lock)
        xSemaphoreGive(s_adc_lock);
}

// Take a consistent copy of the power settings (the config can change from another task).
static void load_cfg(void)
{
    node_cfg_t *c = malloc(sizeof *c);     // too big for this task's stack
    if (!c) {
        ESP_LOGE(TAG, "out of memory: power config not reloaded");
        return;
    }
    cfg_snapshot(c);
    lock();
    s_p = c->power;
    s_broker = c->mqtt_uri[0] != 0;
    unlock();
    free(c);
}

static void adc_setup(void)
{
    lock();
    const power_cfg_t *p = &s_p;
    if (p->batt_pin || p->panel_pin)
        adc_unit_init();
    s_batt_ok = channel_setup(p->batt_pin, &s_batt_ch);
    s_panel_ok = channel_setup(p->panel_pin, &s_panel_ch);
    if (!s_batt_ok)
        s_batt_v = NAN;
    if (!s_panel_ok)
        s_panel_v = NAN;
    unlock();
}

// Averaged raw reading and calibrated millivolts at the pin. False if nothing could be read.
static bool read_pin(adc_channel_t ch, int *raw_out, int *mv_out)
{
    int sum = 0, raw, n = 0;
    for (int i = 0; i < SAMPLES; i++)
        if (adc_oneshot_read(s_adc, ch, &raw) == ESP_OK) {
            sum += raw;
            n++;
        }
    if (!n)
        return false;
    raw = sum / n;
    int mv;
    if (!s_cali || adc_cali_raw_to_voltage(s_cali, raw, &mv) != ESP_OK)
        mv = raw * 2450 / 4095;      // uncalibrated estimate
    *raw_out = raw;
    *mv_out = mv;
    return true;
}

// Volts at the divider input (battery or panel terminal), or NAN.
static float read_volts(adc_channel_t ch, float ratio)
{
    int raw, mv;
    return read_pin(ch, &raw, &mv) ? mv / 1000.0f * ratio : NAN;
}

static void read_all(void)
{
    const power_cfg_t *p = &s_p;
    lock();
    if (s_batt_ok)
        s_batt_v = read_volts(s_batt_ch, p->batt_ratio);
    if (s_panel_ok)
        s_panel_v = read_volts(s_panel_ch, p->panel_ratio);
    unlock();
}

// A battery reading we can act on. Near zero means the divider is not connected: never sleep on that.
static bool batt_valid(void) { return !isnan(s_batt_v) && s_batt_v > 1.0f; }

// ---- deep sleep ----------------------------------------------------------------------

static void go_to_sleep(pmode_t mode, uint32_t sleep_s, bool radio_up)
{
    int64_t now = node_epoch_ms();
    ESP_LOGW(TAG, "%s: sleeping %lu s (battery %.2f V, panel %.2f V)", mode_str(mode), (unsigned long)sleep_s,
             s_batt_v, s_panel_v);
    if (radio_up) {
        // Stop the scan first so no more advert batches queue up ahead of the notice: on a weak Wi-Fi
        // link the notice can be delayed behind queued batches long enough for the broker to send the
        // last will ("offline") instead, and the server would raise a false alert.
        ble_scan_pause();
        char buf[256];
        int n = snprintf(buf, sizeof buf,
                         "{\"state\":\"sleeping\",\"mode\":\"%s\",\"until\":%lld,\"sleep_s\":%lu,\"batt_v\":%.2f,"
                         "\"panel_v\":%.2f,\"wakes\":%lu}",
                         mode_str(mode), now ? now + (int64_t)sleep_s * 1000 : 0LL, (unsigned long)sleep_s,
                         isnan(s_batt_v) ? 0.0f : s_batt_v, isnan(s_panel_v) ? 0.0f : s_panel_v,
                         (unsigned long)r_wakes);
        mqtt_link_sleep(buf, n, SLEEP_NOTICE_WAIT_MS);
        esp_wifi_stop();
    }
    r_mode = (uint8_t)mode;
    r_slept_s += sleep_s;
    esp_sleep_enable_timer_wakeup((uint64_t)sleep_s * 1000000ULL);
    esp_deep_sleep_start();
}

// Why the node may not sleep right now, or NULL.
static const char *hold_reason(const power_cfg_t *p, int64_t up_s)
{
    if (!p->sleep)
        return "sleep_disabled";
    if (!s_woke && up_s < BOOT_HOLD_S)
        return "boot";
    if (esp_timer_get_time() < s_stay_until_us)
        return "stay_awake";
    if (ota_pending_verify() || ota_busy())
        return "ota";
    if (gatt_active())
        return "gatt";
    wifi_info_t w;
    wifi_mgr_get_info(&w);
    if (w.ap_active)
        return "setup_ap";
    if (up_s < p->awake_s)
        return "awake";
    mqtt_info_t m;
    mqtt_link_get_info(&m);
    if (s_broker && !(mqtt_link_connected() && m.connected_s >= REPORTED_S) && up_s < REPORT_MAX_S)
        return "reporting";
    return NULL;
}

// The daytime mode: full, or eco on a battery node with power.eco set (full again while there's
// power to spare: panel lit and battery charged).
static pmode_t day_mode(const power_cfg_t *p, pmode_t prev)
{
    if (!p->eco || !batt_valid())
        return MODE_FULL;
    bool full = prev == MODE_FULL;
    float panel_min = p->eco_full_panel_v > p->light_v ? p->eco_full_panel_v : p->light_v;
    if (p->eco_full_v > 0.0f && s_panel_ok && !isnan(s_panel_v) &&
        s_panel_v > (full ? panel_min - ECO_PANEL_HYST_V : panel_min) &&
        s_batt_v >= (full ? p->eco_full_v - ECO_FULL_HYST_V : p->eco_full_v))
        return MODE_FULL;
    return MODE_ECO;
}

static pmode_t decide(const power_cfg_t *p, pmode_t prev)
{
    if (!s_batt_ok && !s_panel_ok)
        return MODE_OFF;
    if (batt_valid()) {
        if (s_batt_v < p->low_v)
            return MODE_SURVIVAL;
        if (prev == MODE_SURVIVAL && s_batt_v < p->ok_v)
            return MODE_SURVIVAL;
    }
    pmode_t day = day_mode(p, prev);
    if (!s_panel_ok || isnan(s_panel_v))
        return day;
    int64_t now = esp_timer_get_time();
    if (s_panel_v > p->light_v) {
        s_dark_since_us = -1;
        return day;
    }
    if (s_panel_v < p->dark_v) {
        if (s_dark_since_us < 0)
            s_dark_since_us = now;
        // Woken from a night or eco sleep and dark: no need to confirm it (an eco wake is too short to
        // wait DARK_CONFIRM_S, and a passing shadow only stretches one sleep to the night period).
        if ((s_cycle && (r_mode == MODE_NIGHT || r_mode == MODE_ECO)) ||
            now - s_dark_since_us >= DARK_CONFIRM_S * 1000000LL)
            return MODE_NIGHT;
        return prev == MODE_NIGHT ? MODE_NIGHT : day;
    }
    // Between the thresholds (dawn, dusk): keep what we had.
    return prev == MODE_NIGHT ? MODE_NIGHT : day;
}

static bool mode_sleeps(pmode_t m) { return m == MODE_NIGHT || m == MODE_SURVIVAL || m == MODE_ECO; }

static uint32_t period_s(const power_cfg_t *p, pmode_t m)
{
    switch (m) {
    case MODE_NIGHT:    return p->night_wake_min * 60;
    case MODE_ECO:      return p->eco_wake_min * 60;
    default:            return p->survival_wake_min * 60;
    }
}

// One reading and decision; may not return (deep sleep).
static void power_step(pmode_t *mode)
{
    if (s_reconfig) {
        s_reconfig = false;
        load_cfg();
        adc_setup();
    }
    const power_cfg_t *p = &s_p;
    if (s_batt_ok || s_panel_ok)
        read_all();
    pmode_t m = decide(p, *mode);
    if (m != *mode)
        ESP_LOGI(TAG, "mode %s -> %s (battery %.2f V, panel %.2f V)", mode_str(*mode), mode_str(m), s_batt_v,
                 s_panel_v);
    *mode = s_mode = m;
    if (m == MODE_FULL)
        s_cycle = false;    // a fresh day: later sleeps start their own cycle
    int64_t up_s = esp_timer_get_time() / 1000000;
    const char *hold = mode_sleeps(m) ? hold_reason(p, up_s) : NULL;
    s_hold = hold ? hold : "";
    if (mode_sleeps(m) && !hold) {
        uint32_t period = period_s(p, m);
        // Wake on a steady period, counted from when this wake started.
        int64_t s = s_cycle ? (int64_t)period - up_s : (int64_t)period;
        go_to_sleep(m, s < MIN_SLEEP_S ? MIN_SLEEP_S : (uint32_t)s, true);
    }
}

static void power_task(void *arg)
{
    pmode_t mode = s_woke ? (pmode_t)r_mode : MODE_FULL;
    for (;;) {
        power_step(&mode);
        vTaskDelay(pdMS_TO_TICKS(POLL_MS));
    }
}

// ---- public --------------------------------------------------------------------------

void power_early(void)
{
    s_adc_lock = xSemaphoreCreateMutex();
    s_woke = s_cycle = esp_reset_reason() == ESP_RST_DEEPSLEEP;
    if (s_woke)
        r_wakes++;
    else
        r_wakes = r_slept_s = r_mode = 0;
    load_cfg();
    adc_setup();
    if (!s_batt_ok && !s_panel_ok)
        return;
    read_all();
    const power_cfg_t *p = &s_p;
    ESP_LOGI(TAG, "battery %.2f V, panel %.2f V%s", s_batt_v, s_panel_v, s_woke ? " (deep-sleep wake)" : "");
    // Too flat to bring the radio up: sleep again straight away. After a sleep wake, and also after a
    // brownout or watchdog reset: a low cell sagging the 3.3 V rail ends in one of those, and bringing
    // Wi-Fi up again would only repeat it. (Some boards with a slow-rising supply even report a
    // power-on or EN press as a watchdog reset.) A software restart (OTA, remote reboot) and a clean
    // power-on always come up, so the node can be reached after an update.
    esp_reset_reason_t rr = esp_reset_reason();
    bool flat_restart = rr == ESP_RST_BROWNOUT || rr == ESP_RST_WDT || rr == ESP_RST_INT_WDT ||
                        rr == ESP_RST_TASK_WDT || rr == ESP_RST_PANIC;
    if (p->sleep && (s_woke || flat_restart) && batt_valid() && s_batt_v < p->crit_v)
        go_to_sleep(MODE_SURVIVAL, p->survival_wake_min * 60, false);
}

esp_err_t power_start(void)
{
    if (xTaskCreate(power_task, "power", 3072, NULL, 3, NULL) != pdPASS)
        return ESP_ERR_NO_MEM;
    return ESP_OK;
}

void power_apply_cfg(void) { s_reconfig = true; }

uint32_t power_stay_awake(uint32_t minutes)
{
    if (minutes > STAY_AWAKE_MAX)
        minutes = STAY_AWAKE_MAX;
    s_stay_until_us = minutes ? esp_timer_get_time() + (int64_t)minutes * 60 * 1000000 : 0;
    ESP_LOGI(TAG, "stay awake: %lu min", (unsigned long)minutes);
    return minutes;
}

static void power_get_info(power_info_t *out)
{
    out->mode = mode_str(s_mode);
    out->hold = (const char *)s_hold;
    out->sleep = s_p.sleep;
    out->batt_v = s_batt_v;
    out->panel_v = s_panel_v;
    out->wakes = r_wakes;
    out->slept_s = r_slept_s;
    int64_t left = s_stay_until_us - esp_timer_get_time();
    out->stay_awake_s = left > 0 ? (uint32_t)(left / 1000000) : 0;
}

int power_json(char *buf, size_t len)
{
    power_info_t i;
    power_get_info(&i);
    if (s_mode == MODE_OFF)
        return snprintf(buf, len, "{\"mode\":\"off\"}");
    char b[12] = "null", pv[12] = "null";
    if (!isnan(i.batt_v))
        snprintf(b, sizeof b, "%.2f", i.batt_v);
    if (!isnan(i.panel_v))
        snprintf(pv, sizeof pv, "%.2f", i.panel_v);
    return snprintf(buf, len,
                    "{\"mode\":\"%s\",\"hold\":\"%s\",\"sleep\":%s,\"batt_v\":%s,\"panel_v\":%s,\"wakes\":%lu,"
                    "\"slept_s\":%lu,\"stay_awake_s\":%lu}",
                    i.mode, i.hold, i.sleep ? "true" : "false", b, pv, (unsigned long)i.wakes,
                    (unsigned long)i.slept_s, (unsigned long)i.stay_awake_s);
}

// Diagnostic: every ADC1 pin (GPIO32-39; GPIO1-4 on a C3), 12 dB attenuation, so wiring and any on-board divider
// can be found. Reading a pin turns it into an analogue input, so don't call this on a board that
// uses those pins for anything digital (the configured battery/panel pins are fine: they are set up
// the same way). raw 4095 means the pin is above the range (~3.1 V); readings above ~2.45 V are rough.
int power_adc_scan_json(char *buf, size_t len)
{
    lock();
    if (!adc_unit_init()) {
        unlock();
        return snprintf(buf, len, "{\"error\":\"ADC1 init failed\"}");
    }
    size_t o = util_appendf(buf, len, 0, "{\"atten_db\":12,\"calibrated\":%s,\"pins\":[", s_cali ? "true" : "false");
    for (int gpio = ADC_PIN_MIN; gpio <= ADC_PIN_MAX; gpio++) {
        adc_channel_t ch;
        int raw = -1, mv = -1;
        if (channel_setup((uint8_t)gpio, &ch))
            read_pin(ch, &raw, &mv);
        o = util_appendf(buf, len, o, "%s{\"gpio\":%d,\"raw\":%d,\"mv\":%d}", gpio > ADC_PIN_MIN ? "," : "", gpio, raw, mv);
    }
    o = util_appendf(buf, len, o, "]}");
    unlock();
    return (int)o;
}
