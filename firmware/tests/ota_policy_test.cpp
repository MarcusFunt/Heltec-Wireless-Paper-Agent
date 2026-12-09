#include "ota_policy.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>

static void expectHex(const uint8_t* bytes, size_t size, const char* expected) {
  static const char hex[] = "0123456789abcdef";
  assert(strlen(expected) == size * 2);
  for (size_t i = 0; i < size; ++i) {
    assert(hex[bytes[i] >> 4] == expected[i * 2]);
    assert(hex[bytes[i] & 15] == expected[i * 2 + 1]);
  }
}

int main() {
  using namespace paper::ota;
  uint8_t nonce[16], digest[32], mac[6] = {0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0xff};
  for (uint8_t i = 0; i < 16; ++i) nonce[i] = i;
  for (uint8_t i = 0; i < 32; ++i) digest[i] = i + 16;
  uint8_t message[256] = {};
  size_t messageSize = 0;
  assert(encodeCanonicalMessage(nonce, digest, mac, "paper", 5, "1.1", 3,
                                "1.6.0-rc.1", 10, "paper-8mb-dual-v1", 17,
                                message, sizeof(message), messageSize));
  expectHex(message, messageSize,
            "50415045522d4f54410001"
            "000102030405060708090a0b0c0d0e0f"
            "101112131415161718191a1b1c1d1e1f202122232425262728292a2b2c2d2e2f"
            "aabbccddeeff000570617065720003312e31000a312e362e302d72632e310011"
            "70617065722d386d622d6475616c2d7631");

  assert(validTargetSemver("1.6.0-rc.1", 10));
  assert(!validTargetSemver("v1.2.3", 6));
  assert(!validTargetSemver("01.2.3", 6));
  assert(!validTargetSemver("1.2.3+build", 11));
  assert(!validTargetSemver("1.2.3-rc..1", 11));
  assert(!validTargetSemver("1.2.3-01", 8));
  assert(compareTargetSemver("1.6.0-rc.1", "1.6.0") < 0);
  assert(compareTargetSemver("1.6.0", "1.6.0") == 0);
  assert(compareTargetSemver("1.7.0", "1.6.9") > 0);

  NonceState nonceState = {true, 1000};
  assert(consumeNonce(nonceState, 60999));
  assert(!nonceState.active);
  assert(!consumeNonce(nonceState, 61000));
  nonceState.active = true; nonceState.issuedAt = 1000;
  assert(!consumeNonce(nonceState, 61000));
  assert(!nonceState.active);

  FailureState failures = {0, false};
  for (int i = 0; i < MAX_FAILED_PROOFS - 1; ++i) recordFailedProof(failures);
  assert(!failures.locked);
  recordFailedProof(failures);
  assert(failures.locked && failures.consecutive == MAX_FAILED_PROOFS);
  assert(LOCKOUT_MS == 300000 && NONCE_LIFETIME_MS == 60000);
  recordSuccessfulProof(failures);
  assert(!failures.locked && failures.consecutive == 0);

  assert(bootHealthPassed(true, true, true, true, true, true));
  assert(!bootHealthPassed(true, true, true, true, false, true));
  assert(PENDING_CONFIRM_TIMEOUT_MS == 300000);
  puts("OTA canonical encoding, target binding, replay, rate limit, and boot health policy passed.");
}
