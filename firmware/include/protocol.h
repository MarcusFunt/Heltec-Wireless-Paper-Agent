#pragma once
#include <stdint.h>
#include <stddef.h>

namespace paper {
#ifdef WIRELESS_TRACKER
constexpr size_t WIDTH = 160, HEIGHT = 80;
#else
constexpr size_t WIDTH = 250, HEIGHT = 122;
#endif
constexpr size_t STRIDE = (WIDTH + 7) / 8;
constexpr size_t FRAME_SIZE = STRIDE * HEIGHT, MAX_BODY = 8192;
}
