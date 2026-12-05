// Seeed_GFX configuration for the TRMNL 7.5" (OG) DIY Kit.
// Based on Seeed's documented EE04 + 7.5" monochrome setup.
extern volatile bool seeedGfxBusyTimedOut;
#define BOARD_SCREEN_COMBO 502
#define USE_XIAO_EPAPER_DISPLAY_BOARD_EE04

// The generic ESP32-S3 Arduino variant used by this build does not declare
// XIAO D-pin aliases. Seeed's XIAO ESP32-S3 pin map assigns D8=GPIO7 and
// D10=GPIO9; combo 502 uses these for panel SPI clock and MOSI.
#ifndef D8
#define D8 7
#endif
#ifndef D10
#define D10 9
#endif
