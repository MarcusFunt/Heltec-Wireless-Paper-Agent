#include "wifi_policy.h"
#include <assert.h>
#include <stdio.h>
int main() {
  using namespace paper;
  assert(WIFI_CONNECT_TIMEOUT_MS == 15000);
  assert(validWifiCredentials(1,0));
  assert(validWifiCredentials(32,8));
  assert(validWifiCredentials(32,63));
  assert(!validWifiCredentials(0,8));
  assert(!validWifiCredentials(33,8));
  assert(!validWifiCredentials(1,1));
  assert(!validWifiCredentials(1,64));
  assert(shouldStartSetupAp(false,false));
  assert(shouldStartSetupAp(false,true));
  assert(shouldStartSetupAp(true,false));
  assert(!shouldStartSetupAp(true,true));
  puts("Wi-Fi policy tests passed: credential bounds and AP fallback decisions.");
}
