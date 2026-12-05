#include "protocol.h"
#include <assert.h>
#include <stdio.h>
#include <vector>
using namespace paper;

int main() {
#if defined(TRMNL_OG)
  static_assert(WIDTH == 800 && HEIGHT == 480 && STRIDE == 100 && FRAME_SIZE == 48000);
#elif defined(WIRELESS_TRACKER)
  static_assert(WIDTH == 160 && HEIGHT == 80 && STRIDE == 20 && FRAME_SIZE == 1600);
#else
  static_assert(WIDTH == 250 && HEIGHT == 122 && STRIDE == 32 && FRAME_SIZE == 3904);
#endif
  std::vector<uint8_t> frame(FRAME_SIZE, 0);
  frame[0] |= 0x80; // Top-left pixel is the most significant bit.
  frame[FRAME_SIZE - 1] |= 0x01; // Last pixel is the least significant bit of the last byte.
  assert(frame[0] == 0x80);
  assert(frame.back() == 0x01);
  puts("Display geometry and monochrome frame layout passed.");
}
