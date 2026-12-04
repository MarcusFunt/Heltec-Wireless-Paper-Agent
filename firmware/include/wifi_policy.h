#pragma once
#include <stddef.h>
#include <stdint.h>

namespace paper {
constexpr uint32_t WIFI_CONNECT_TIMEOUT_MS = 15000;
constexpr uint32_t WIFI_RETRY_FALLBACK_MS = 30000;
constexpr uint32_t WIFI_RESTART_DELAY_MS = 1500;

inline bool validWifiCredentials(size_t ssidBytes, size_t passwordBytes) {
  return ssidBytes > 0 && ssidBytes <= 32 &&
         (passwordBytes == 0 || (passwordBytes >= 8 && passwordBytes <= 63));
}

inline bool shouldStartSetupAp(bool hasSavedNetwork, bool stationConnected) {
  return !hasSavedNetwork || !stationConnected;
}
}
