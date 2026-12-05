
# Seeed e-paper reference

The TRMNL 7.5 OG build uses Seeed_GFX commit 0dfdd7135425be82b5bb4b4b58d74dd51ab29a59 and the Seeed PlatformIO board platform commit b791542c0c85ba67ba434df11d0612fe92fe0a2d.

The included Setup 502 file is an upstream reference copy from Seeed_GFX. It defines the 800 × 480 UC8179 panel and the EE04 pin mapping. The project's firmware/src/driver.h selects Seeed's documented combo 502 for the PlatformIO build. The relevant official configuration is BOARD_SCREEN_COMBO 502 and USE_XIAO_EPAPER_DISPLAY_BOARD_EE04.

The intended target is the TRMNL 7.5 OG kit with a Seeed XIAO ESP32-S3 Plus and EE04 e-paper display board. Confirm the exact board combination before flashing. The full-refresh library call is used; there is no partial-refresh path in this agent target.

The Seeed_GFX license is included in this directory. The Seeed board platform is an Apache-2.0 build dependency declared in firmware/platformio.ini.
