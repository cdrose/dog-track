idf_component_register(
    SRCS "main.c" "config.c" "wifi_mgr.c" "ble_scan.c" "mqtt_link.c" "web.c" "ota.c" "auth.c" "gatt.c" "power.c" "blegw_util.c"
    INCLUDE_DIRS "."
    EMBED_TXTFILES "web/index.html"
)
