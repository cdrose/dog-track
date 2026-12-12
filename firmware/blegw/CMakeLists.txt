cmake_minimum_required(VERSION 3.16)

# Firmware version reported by /api/v1/status and embedded in the image header.
# Bump this for every image you intend to OTA so you can tell builds apart.
set(PROJECT_VER "0.7.0")

# The sources live in src/ (PlatformIO's layout). PlatformIO registers that directory itself; for a
# plain ESP-IDF build (idf.py build) add it as a component here.
if(NOT EXTRA_COMPONENT_DIRS)
    set(EXTRA_COMPONENT_DIRS src)
endif()

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(blegw)
