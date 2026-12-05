#pragma once
#include <stdint.h>
#include <stddef.h>

namespace paper {
#if defined(TRMNL_OG)
constexpr size_t WIDTH = 800, HEIGHT = 480;
#elif defined(WIRELESS_TRACKER)
constexpr size_t WIDTH = 160, HEIGHT = 80;
#else
constexpr size_t WIDTH = 250, HEIGHT = 122;
#endif
constexpr size_t STRIDE = (WIDTH + 7) / 8;
constexpr size_t FRAME_SIZE = STRIDE * HEIGHT;
constexpr size_t MAX_JSON_BODY = 8192;
constexpr size_t MAX_BODY = FRAME_SIZE > MAX_JSON_BODY ? FRAME_SIZE : MAX_JSON_BODY;
}
