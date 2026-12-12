#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include "esp_err.h"
typedef void *httpd_req_t;
typedef void *httpd_handle_t;
typedef int TaskHandle_t;
#define pdPASS 1
#define pdMS_TO_TICKS(x) (x)
#define RTC_DATA_ATTR
#define ESP_LOGI(t, ...) do { printf("  [I] " __VA_ARGS__); printf("\n"); } while (0)
#define ESP_LOGW(t, ...) do { printf("  [W] " __VA_ARGS__); printf("\n"); } while (0)
#define ESP_LOGE(t, ...) do { printf("  [E] " __VA_ARGS__); printf("\n"); } while (0)
typedef int adc_channel_t;
typedef int adc_unit_t;
typedef void *adc_oneshot_unit_handle_t;
typedef void *adc_cali_handle_t;
#define ADC_UNIT_1 0
#define ADC_ATTEN_DB_12 3
#define ADC_BITWIDTH_DEFAULT 0
typedef struct { int unit_id; } adc_oneshot_unit_init_cfg_t;
typedef struct { int atten, bitwidth; } adc_oneshot_chan_cfg_t;
typedef struct { int unit_id, atten, bitwidth, default_vref; } adc_cali_line_fitting_config_t;
esp_err_t adc_oneshot_new_unit(const adc_oneshot_unit_init_cfg_t *, adc_oneshot_unit_handle_t *);
esp_err_t adc_cali_create_scheme_line_fitting(const adc_cali_line_fitting_config_t *, adc_cali_handle_t *);
esp_err_t adc_oneshot_io_to_channel(int gpio, adc_unit_t *unit, adc_channel_t *ch);
esp_err_t adc_oneshot_config_channel(adc_oneshot_unit_handle_t, adc_channel_t, const adc_oneshot_chan_cfg_t *);
esp_err_t adc_oneshot_read(adc_oneshot_unit_handle_t, adc_channel_t, int *);
esp_err_t adc_cali_raw_to_voltage(adc_cali_handle_t, int raw, int *mv);
typedef enum { ESP_RST_POWERON = 1, ESP_RST_EXT = 2, ESP_RST_SW = 3, ESP_RST_PANIC = 4, ESP_RST_INT_WDT = 5,
               ESP_RST_TASK_WDT = 6, ESP_RST_WDT = 7, ESP_RST_DEEPSLEEP = 8, ESP_RST_BROWNOUT = 9 } esp_reset_reason_t;
esp_reset_reason_t esp_reset_reason(void);
int64_t esp_timer_get_time(void);
esp_err_t esp_wifi_stop(void);
esp_err_t esp_sleep_enable_timer_wakeup(uint64_t us);
void esp_deep_sleep_start(void);
void vTaskDelay(int);
int xTaskCreate(void (*)(void *), const char *, int, void *, int, void *);
typedef void *SemaphoreHandle_t;
#define portMAX_DELAY 0xffffffff
static inline SemaphoreHandle_t xSemaphoreCreateMutex(void) { return (void *)1; }
static inline int xSemaphoreTake(SemaphoreHandle_t s, unsigned t) { return 1; }
static inline int xSemaphoreGive(SemaphoreHandle_t s) { return 1; }
