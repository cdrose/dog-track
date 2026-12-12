#!/bin/sh
# Runs before Mosquitto (the compose entrypoint). On the first start it creates the dynamic-security
# config, with the server's account "dogtrack" as its admin, from the Docker secret. After that the file
# belongs to Mosquitto and the server manages the node accounts over MQTT.
set -eu
CFG=/mosquitto/data/dynamic-security.json
SECRET=/run/secrets/mqtt_server_password
if [ ! -f /usr/lib/mosquitto_dynamic_security.so ]; then
    echo "init: this image has no dynamic-security plugin at /usr/lib/mosquitto_dynamic_security.so" >&2
    exit 1
fi
if [ ! -s "$CFG" ]; then
    if [ ! -s "$SECRET" ]; then
        echo "init: $SECRET is missing (see server/deploy/README.md: create secrets/mqtt_server_password)" >&2
        exit 1
    fi
    mosquitto_ctrl dynsec init "$CFG" dogtrack "$(cat "$SECRET")" >/dev/null
    chown mosquitto:mosquitto "$CFG"
    chmod 600 "$CFG"
    echo "init: created $CFG with the server account as admin"
fi
exec /docker-entrypoint.sh "$@"
