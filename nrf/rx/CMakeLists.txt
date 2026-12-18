cmake_minimum_required(VERSION 3.20.0)

# -DFILE_SUFFIX=spi selects the SPI transport (docs/spi-transport.md): Zephyr
# then uses prj_spi.conf INSTEAD of prj.conf, and boards/<board>_spi.overlay/.conf.

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})

project(dect_cam_rx)

target_sources(app PRIVATE
    src/main.c
    src/radio.c
    src/ctrl.c
)

if(CONFIG_DECTCAM_TRANSPORT_SPI)
    target_sources(app PRIVATE src/spis_out.c ../common/spis_link.c)
    target_sources_ifdef(CONFIG_DECTCAM_RX_SPI_TESTGEN app PRIVATE src/spi_testgen.c)
else()
    target_sources(app PRIVATE src/uart_out.c)
endif()

target_include_directories(app PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../common)
