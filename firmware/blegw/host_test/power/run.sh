#!/bin/sh
# Host test of src/power.c's mode logic (ESP-IDF calls stubbed). Needs gcc: run under WSL or Linux.
#   sh host_test/power/run.sh               (Linux, from firmware/blegw)
#   wsl --exec sh "/mnt/c/<path to>/firmware/blegw/host_test/power/run.sh"   (Windows)
set -e
here="$(cd "$(dirname "$0")" && pwd)"
src="$here/../../src"
gcc -Wall -Wno-unused-function -I"$here/inc" -I"$src" "-DPOWER_C=\"$src/power.c\"" "$here/test.c" "$src/blegw_util.c" -o /tmp/blegw_power_test -lm
/tmp/blegw_power_test | grep -v '^  \[I\]'
