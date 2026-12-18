cmake_minimum_required(VERSION 3.20.0)

# -DFILE_SUFFIX=spi selects the SPI transport (docs/spi-transport.md): Zephyr
# then uses prj_spi.conf INSTEAD of prj.conf, and boards/<board>_spi.overlay/.conf.

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})

project(dect_cam_tx)

target_sources(app PRIVATE
    src/main.c
    src/radio.c
    src/camctl.c
    src/ctrl.c
    ../common/pkt_stream.c
)

if(CONFIG_DECTCAM_TRANSPORT_SPI)
    target_sources(app PRIVATE src/spis_in.c ../common/spis_link.c)
else()
    target_sources(app PRIVATE src/uart_in.c)
endif()

# Shared protocol / config headers live one level up, outside this app.
target_include_directories(app PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../common)
