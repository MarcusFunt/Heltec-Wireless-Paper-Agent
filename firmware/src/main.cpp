#include <Arduino.h>
#include <string.h>
#include <WiFi.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <ArduinoJson.h>
#include "board_screen.h"
#include <esp_wifi.h>
#include <esp_timer.h>
#include <esp_system.h>
#include <esp_mac.h>
#include <esp_heap_caps.h>
#include <esp_ota_ops.h>
#include <esp_partition.h>
#include <sdkconfig.h>
#include <stdlib.h>
#include <mbedtls/md.h>
#include <mbedtls/sha256.h>
#include "protocol.h"
#include "ota_policy.h"
#include "wifi_policy.h"
#include "wifi_setup.h"
#include "web_ui.h"
#include "api_docs.h"
#include "firmware_version.h"

#if !CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE
#error "Firmware updates require ESP-IDF bootloader rollback support"
#endif

using namespace paper;

#ifdef TRMNL_OG
volatile bool seeedGfxBusyTimedOut = false;
#endif
Screen screen;
class ApiServer : public WebServer {
 public:
  ApiServer() : WebServer(80) {}
  void bodyTimeout() { _currentClient.Stream::setTimeout(500); }
};
ApiServer server;
DNSServer dns;
Preferences prefs;
uint8_t* allocateFrameBuffer(size_t bytes) {
#ifdef TRMNL_OG
  return static_cast<uint8_t*>(heap_caps_calloc(1, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
#else
  return static_cast<uint8_t*>(calloc(1, bytes));
#endif
}
class Canvas : public GFX {
 public:
  Canvas() : GFX(paper::WIDTH, paper::HEIGHT) {}
  uint8_t* pixels = nullptr;
  bool allocate() { pixels = allocateFrameBuffer(FRAME_SIZE); return pixels != nullptr; }
  uint8_t* getBuffer() { return pixels; }
  void drawPixel(int16_t x, int16_t y, uint16_t color) override {
    if (!pixels || x < 0 || x >= int(WIDTH) || y < 0 || y >= int(HEIGHT)) return;
    uint8_t& b = pixels[y * STRIDE + x / 8]; uint8_t mask = 0x80 >> (x % 8);
    if (color) b |= mask; else b &= ~mask;
  }
};
Canvas canvas;
// The queue transfers only a job ID; a single PSRAM frame remains stable until
// the panel worker finishes, avoiding a 48 KB queue item on TRMNL.
struct FrameJob { uint32_t id; };
QueueHandle_t jobs;
SemaphoreHandle_t frameLock;
uint8_t* front = nullptr;
uint8_t* pendingFrame = nullptr;
volatile bool displayBusy = false, displayFailed = false;
volatile uint32_t completed = 0;
uint32_t nextJob = 1, accepted = 0;
volatile uint32_t failedJob = 0;
bool wifiConfigured = false, provisioningMode = false, restartPending = false;
uint32_t wifiRetryAt = 0, restartAt = 0, stationLostAt = 0;
String apName, hostname, lastError;
String apiToken, apPassword;
bool provisionRecoveryFailed = false;
char usbCommandLine[512];
size_t usbCommandLength = 0;
bool usbCommandOverflow = false;
int powerSaveResult = 0;
paper::ota::NonceState otaNonce = {false, 0};
uint8_t otaNonceValue[16] = {};
paper::ota::FailureState otaFailures = {0, false};
uint32_t otaLockoutStartedAt = 0;
bool otaPendingVerify = false, otaPendingHealthPassed = false, apiServerStarted = false;
uint32_t otaPendingStartedAt = 0, bootSplashJob = 0;
struct OtaUploadState {
  esp_ota_handle_t handle = 0;
  const esp_partition_t* partition = nullptr;
  mbedtls_sha256_context sha;
  bool shaInitialized = false;
  bool handleActive = false;
  bool completed = false;
  String error;
  size_t expectedSize = 0;
  size_t receivedSize = 0;
  uint8_t expectedDigest[32] = {};
} otaUpload;
uint8_t* httpBody = nullptr;
size_t httpSize = 0;
bool httpComplete = false, httpOverflow = false;
uint64_t uptimeMs() { return uint64_t(esp_timer_get_time()) / 1000; }
String preferenceString(const char* key) {
  return prefs.isKey(key) ? prefs.getString(key) : String();
}
bool safeWifiText(const String& value);
bool validHex64(const String& value) {
  if (value.length() != 64) return false;
  for (size_t i = 0; i < value.length(); ++i) {
    char c = value[i];
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'))) return false;
  }
  return true;
}
String normalizedHex64(String value) {
  if (!validHex64(value)) return String();
  value.toLowerCase();
  return value;
}
String randomHex64() {
  static const char hex[] = "0123456789abcdef";
  String value; value.reserve(64);
  for (int i = 0; i < 32; ++i) {
    uint8_t byte = uint8_t(esp_random());
    value += hex[byte >> 4]; value += hex[byte & 15];
  }
  return value;
}
bool deviceMacBytes(uint8_t mac[6]) {
  return mac && esp_efuse_mac_get_default(mac) == ESP_OK;
}
String deviceIdentity() {
  uint8_t mac[6];
  if (!deviceMacBytes(mac)) return String();
  static const char hex[] = "0123456789abcdef";
  char value[13];
  for (size_t i = 0; i < sizeof(mac); ++i) {
    value[i * 2] = hex[mac[i] >> 4];
    value[i * 2 + 1] = hex[mac[i] & 0x0f];
  }
  value[12] = '\0';
  return String(value);
}
void clearOtaFailureState();
void initOtaSecurityState();
void inspectPendingOta();
void tickPendingOta();
uint32_t otaConfirmSecondsRemaining();
void sendUsbReply(JsonDocument& document) {
  document["protocol"] = "PAPER-USB/1";
  String output; serializeJson(document, output); Serial.println(output);
}
void sendUsbError(const char* code) {
  JsonDocument response; response["ok"] = false; response["error"] = code; sendUsbReply(response);
}
bool applyProvisioningStage() {
  String payload = preferenceString("provision_stage");
  if (!payload.length()) return true;
  JsonDocument stage;
  if (deserializeJson(stage, payload) || !stage["ssid"].is<const char*>() ||
      !stage["wifi_password"].is<const char*>() || !stage["ota_key"].is<const char*>()) {
    prefs.remove("provision_stage");
    return false;
  }
  String ssid = stage["ssid"].as<String>();
  String wifiPassword = stage["wifi_password"].as<String>();
  String otaKey = stage["ota_key"].as<String>();
  if (!paper::validWifiCredentials(ssid.length(), wifiPassword.length()) ||
      !safeWifiText(ssid) || !safeWifiText(wifiPassword) || !validHex64(otaKey)) {
    prefs.remove("provision_stage");
    return false;
  }
  if (!prefs.putString("wifi_ssid", ssid) ||
      !prefs.putString("wifi_password", wifiPassword) ||
      !prefs.putString("ota_key", otaKey)) return false;
  prefs.remove("provision_stage");
  return true;
}
void processUsbCommand(const char* line) {
  JsonDocument request;
  if (deserializeJson(request, line)) { sendUsbError("invalid_json"); return; }
  if (String(request["protocol"] | "") != "PAPER-USB/1") { sendUsbError("unsupported_protocol"); return; }
  String op = request["op"] | "";
  if (op == "identify" || op == "enroll") {
    JsonDocument d;
    d["ok"] = true; d["device_id"] = deviceIdentity();
    d["model_slug"] = BOARD_MODEL_SLUG; d["board_model"] = BOARD_MODEL;
    d["hardware_revision"] = BOARD_HARDWARE_REVISION;
    d["firmware_revision"] = PAPER_AGENT_FIRMWARE_REVISION;
    // Routine USB probes must never retrieve the API credential. `enroll` is
    // reserved for the explicit first-time host enrollment confirmation.
    if (op == "enroll") d["api_token"] = apiToken;
    d["ota_protocol"] = PAPER_AGENT_OTA_PROTOCOL; d["layout_id"] = PAPER_AGENT_LAYOUT_ID;
    d["app_capacity"] = PAPER_AGENT_APP_CAPACITY_BYTES; sendUsbReply(d); return;
  }
  if (op == "provision") {
    if (!request["ssid"].is<const char*>() || !request["wifi_password"].is<const char*>() ||
        !request["ota_key"].is<const char*>()) { sendUsbError("missing_provisioning_fields"); return; }
    String ssid = request["ssid"].as<String>();
    String wifiPassword = request["wifi_password"].as<String>();
    String otaKey = normalizedHex64(request["ota_key"].as<String>());
    if (!paper::validWifiCredentials(ssid.length(), wifiPassword.length()) ||
        !safeWifiText(ssid) || !safeWifiText(wifiPassword) || !otaKey.length()) {
      sendUsbError("invalid_provisioning_fields"); return;
    }
    JsonDocument stage;
    stage["ssid"] = ssid; stage["wifi_password"] = wifiPassword; stage["ota_key"] = otaKey;
    String payload; serializeJson(stage, payload);
    if (!prefs.putString("provision_stage", payload) || !applyProvisioningStage()) {
      request.clear(); stage.clear(); payload = ""; wifiPassword = ""; otaKey = "";
      sendUsbError("provisioning_storage_failed"); return;
    }
    wifiConfigured = true;
    clearOtaFailureState();
    request.clear(); stage.clear(); payload = ""; wifiPassword = ""; otaKey = "";
    JsonDocument response; response["ok"] = true; response["restarting"] = true;
    sendUsbReply(response); restartPending = true; restartAt = millis() + 1800; return;
  }
  if (op == "rotate_prepare") {
    String next = normalizedHex64(preferenceString("api_next"));
    if (!next.length()) { next = randomHex64(); if (!prefs.putString("api_next", next)) { sendUsbError("token_storage_failed"); return; } }
    JsonDocument response; response["ok"] = true; response["api_token"] = next;
    response["device_id"] = deviceIdentity(); response["model_slug"] = BOARD_MODEL_SLUG;
    response["hardware_revision"] = BOARD_HARDWARE_REVISION;
    response["firmware_revision"] = PAPER_AGENT_FIRMWARE_REVISION;
    sendUsbReply(response); return;
  }
  if (op == "rotate_commit") {
    String candidate = normalizedHex64(request["api_token"] | "");
    if (!candidate.length()) { sendUsbError("invalid_api_token"); return; }
    String staged = normalizedHex64(preferenceString("api_next"));
    if (candidate == apiToken) {
      if (staged == candidate) prefs.remove("api_next");
      clearOtaFailureState();
      JsonDocument response; response["ok"] = true; response["committed"] = true; sendUsbReply(response); return;
    }
    if (!staged.length() || staged != candidate) { sendUsbError("rotation_not_prepared"); return; }
    if (!prefs.putString("api_token", candidate)) { sendUsbError("token_storage_failed"); return; }
    apiToken = candidate; prefs.remove("api_next");
    clearOtaFailureState();
    JsonDocument response; response["ok"] = true; response["committed"] = true; sendUsbReply(response); return;
  }
  sendUsbError("unknown_operation");
}
void pollUsbCommands() {
  while (Serial.available()) {
    int byte = Serial.read();
    if (byte == '\r') continue;
    if (byte == '\n') {
      if (usbCommandOverflow) sendUsbError("command_too_large");
      else if (usbCommandLength) { usbCommandLine[usbCommandLength] = '\0'; processUsbCommand(usbCommandLine); }
      memset(usbCommandLine, 0, sizeof(usbCommandLine)); usbCommandLength = 0; usbCommandOverflow = false;
    } else if (usbCommandLength < sizeof(usbCommandLine) - 1) {
      usbCommandLine[usbCommandLength++] = char(byte);
    } else usbCommandOverflow = true;
  }
}

void readHttpBody() {
  // The core's plain String parser truncates binary at a zero byte. Stream
  // bounded raw bodies instead, for both JSON and framebuffer requests.
  if (server.header("Content-Type").startsWith("multipart/")) {
    httpSize = 0; httpComplete = false; httpOverflow = true; return;
  }
  HTTPRaw& raw = server.raw();
  if (raw.status == RAW_START) { server.bodyTimeout(); httpSize = 0; httpComplete = false; httpOverflow = false; }
  else if (raw.status == RAW_WRITE) {
    if (httpSize + raw.currentSize > MAX_BODY) httpOverflow = true;
    if (!httpOverflow) memcpy(httpBody + httpSize, raw.buf, raw.currentSize);
    httpSize += raw.currentSize;
  } else if (raw.status == RAW_END) httpComplete = !httpOverflow;
  else if (raw.status == RAW_ABORTED) httpComplete = false;
}
bool readJson(JsonDocument& doc) {
  return httpComplete && !httpOverflow && httpSize <= MAX_JSON_BODY &&
         !deserializeJson(doc, httpBody, httpSize);
}

void reply(int code, const String& body) {
  server.sendHeader("Cache-Control", "no-store");
  server.send(code, "application/json", body);
}
void errorReply(int code, const String& message) {
  JsonDocument doc; doc["error"] = message; String body; serializeJson(doc, body); reply(code, body);
}
bool authorizedRequest() {
  String supplied=server.header("Authorization");
  String expected="Bearer "+apiToken;
  if(supplied.length()!=expected.length())return false;
  uint8_t difference=0;
  for(size_t i=0;i<expected.length();++i)difference|=uint8_t(supplied[i])^uint8_t(expected[i]);
  return difference==0;
}
template<typename Handler>
void apiRoute(const char* path, HTTPMethod method, Handler handler) {
  server.on(path,method,[handler] { if(!authorizedRequest()){errorReply(401,"Missing or invalid bearer token");return;} handler(); });
}
template<typename Handler,typename BodyHandler>
void apiRoute(const char* path, HTTPMethod method, Handler handler, BodyHandler bodyHandler) {
  server.on(path,method,[handler] { if(!authorizedRequest()){errorReply(401,"Missing or invalid bearer token");return;} handler(); },bodyHandler);
}

bool decodeHex(const String& input, uint8_t* output, size_t outputSize) {
  if (!output || input.length() != outputSize * 2) return false;
  for (size_t i = 0; i < outputSize; ++i) {
    auto nibble = [](char c) -> int {
      if (c >= '0' && c <= '9') return c - '0';
      if (c >= 'a' && c <= 'f') return c - 'a' + 10;
      if (c >= 'A' && c <= 'F') return c - 'A' + 10;
      return -1;
    };
    int high = nibble(input[i * 2]), low = nibble(input[i * 2 + 1]);
    if (high < 0 || low < 0) return false;
    output[i] = uint8_t((high << 4) | low);
  }
  return true;
}
String encodeHex(const uint8_t* input, size_t size) {
  static const char hex[] = "0123456789abcdef";
  String out; out.reserve(size * 2);
  for (size_t i = 0; i < size; ++i) {
    out += hex[input[i] >> 4]; out += hex[input[i] & 15];
  }
  return out;
}
bool constantTimeEqual(const uint8_t* left, const uint8_t* right, size_t size) {
  uint8_t difference = 0;
  for (size_t i = 0; i < size; ++i) difference |= left[i] ^ right[i];
  return difference == 0;
}
bool parseDecimalSize(const String& input, size_t maximum, size_t& output) {
  if (!input.length()) return false;
  size_t result = 0;
  for (size_t i = 0; i < input.length(); ++i) {
    char c = input[i];
    if (c < '0' || c > '9') return false;
    size_t digit = size_t(c - '0');
    if (result > (maximum - digit) / 10) return false;
    result = result * 10 + digit;
  }
  output = result;
  return true;
}
void clearOtaFailureState() {
  paper::ota::recordSuccessfulProof(otaFailures);
  otaLockoutStartedAt = 0;
  prefs.putUInt("ota_failures", 0);
  prefs.remove("ota_locked");
}
void initOtaSecurityState() {
  uint32_t failures = prefs.getUInt("ota_failures", 0);
  if (failures > paper::ota::MAX_FAILED_PROOFS) failures = paper::ota::MAX_FAILED_PROOFS;
  otaFailures.consecutive = uint8_t(failures);
  otaFailures.locked = failures >= paper::ota::MAX_FAILED_PROOFS || prefs.getBool("ota_locked", false);
  if (otaFailures.locked) {
    otaFailures.consecutive = paper::ota::MAX_FAILED_PROOFS;
    otaLockoutStartedAt = millis(); // a reboot restarts the full five-minute delay
  }
}
void recordOtaProofFailure() {
  paper::ota::recordFailedProof(otaFailures);
  prefs.putUInt("ota_failures", otaFailures.consecutive);
  if (otaFailures.locked) {
    otaLockoutStartedAt = millis();
    prefs.putBool("ota_locked", true);
  }
}
bool otaLockoutActive() {
  if (!otaFailures.locked) return false;
  if (uint32_t(millis() - otaLockoutStartedAt) < paper::ota::LOCKOUT_MS) return true;
  clearOtaFailureState();
  return false;
}
bool otaSupportedBuild() {
#if defined(TRMNL_OG) || defined(WIRELESS_PAPER)
  return true;
#else
  return false;
#endif
}
uint32_t otaConfirmSecondsRemaining() {
  if (!otaPendingVerify) return 0;
  uint32_t elapsed = uint32_t(millis() - otaPendingStartedAt);
  if (elapsed >= paper::ota::PENDING_CONFIRM_TIMEOUT_MS) return 0;
  return (paper::ota::PENDING_CONFIRM_TIMEOUT_MS - elapsed + 999) / 1000;
}
void inspectPendingOta() {
  const esp_partition_t* running = esp_ota_get_running_partition();
  esp_ota_img_states_t state;
  if (running && esp_ota_get_state_partition(running, &state) == ESP_OK && state == ESP_OTA_IMG_PENDING_VERIFY) {
    otaPendingVerify = true;
    otaPendingStartedAt = millis();
  }
}
bool pendingOtaLocalHealth() {
  bool nvs = prefs.isKey("api_token") && prefs.isKey("ota_key") &&
             !provisionRecoveryFailed && validHex64(apiToken) && validHex64(preferenceString("ota_key"));
  bool knownModel = strcmp(BOARD_MODEL_SLUG, "paper") == 0 || strcmp(BOARD_MODEL_SLUG, "trmnl_og") == 0;
  bool knownHardware = strcmp(BOARD_HARDWARE_REVISION, "1.1") == 0 ||
                       strcmp(BOARD_HARDWARE_REVISION, "1.2") == 0 ||
                       strcmp(BOARD_HARDWARE_REVISION, "og") == 0;
  bool identity = otaSupportedBuild() && deviceIdentity().length() == 12 && knownModel && knownHardware;
  bool layout = PAPER_AGENT_OTA_PROTOCOL == 1 &&
                strcmp(PAPER_AGENT_LAYOUT_ID, "paper-8mb-dual-v1") == 0 &&
                PAPER_AGENT_APP_CAPACITY_BYTES == 0x330000;
  bool display = bootSplashJob && completed >= bootSplashJob && !displayFailed;
#if defined(TRMNL_OG)
  display = display && screen.ready() && !screen.initFailed;
#endif
  bool recoveryNetwork = WiFi.status() == WL_CONNECTED ||
                         (bool(WiFi.getMode() & WIFI_AP) && WiFi.softAPIP() != IPAddress(0,0,0,0));
  return paper::ota::bootHealthPassed(nvs, identity, layout, apiServerStarted, display, recoveryNetwork);
}
void rejectPendingOta() {
  esp_ota_mark_app_invalid_rollback_and_reboot();
  ESP.restart();
  while (true) delay(1000);
}
void tickPendingOta() {
  if (!otaPendingVerify || otaPendingHealthPassed) return;
  if (otaConfirmSecondsRemaining() == 0) { rejectPendingOta(); return; }
  if (!bootSplashJob || (completed < bootSplashJob && !displayFailed)) return;
  if (!pendingOtaLocalHealth()) { rejectPendingOta(); return; }
  otaPendingHealthPassed = true;
}
void otaChallenge() {
  if (!otaSupportedBuild()) { errorReply(409, "ota_not_supported_on_this_board"); return; }
  if (otaPendingVerify) { errorReply(409, "ota_confirmation_pending"); return; }
  if (otaLockoutActive()) { errorReply(429, "ota_rate_limited"); return; }
  if (!validHex64(preferenceString("ota_key"))) { errorReply(409, "ota_key_not_provisioned"); return; }
  esp_fill_random(otaNonceValue, sizeof(otaNonceValue));
  otaNonce.active = true; otaNonce.issuedAt = millis();
  JsonDocument d;
  d["nonce"] = encodeHex(otaNonceValue, sizeof(otaNonceValue));
  d["nonce_expires_seconds"] = paper::ota::NONCE_LIFETIME_MS / 1000;
  d["device_id"] = deviceIdentity(); d["model_slug"] = BOARD_MODEL_SLUG;
  d["hardware_revision"] = BOARD_HARDWARE_REVISION;
  d["firmware_revision"] = PAPER_AGENT_FIRMWARE_REVISION;
  d["ota_protocol"] = PAPER_AGENT_OTA_PROTOCOL; d["layout_id"] = PAPER_AGENT_LAYOUT_ID;
  String body; serializeJson(d, body); reply(200, body);
}

bool beginOtaUpload() {
  if (!authorizedRequest()) { otaUpload.error = "invalid_api_token"; return false; }
  if (!otaSupportedBuild()) { otaUpload.error = "ota_not_supported_on_this_board"; return false; }
  if (otaPendingVerify) { otaUpload.error = "ota_confirmation_pending"; return false; }
  if (otaLockoutActive()) { otaUpload.error = "ota_rate_limited"; return false; }

  bool hadLiveNonce = paper::ota::consumeNonce(otaNonce, millis());
  uint8_t suppliedNonce[16], suppliedDigest[32], suppliedProof[32], suppliedMac[6];
  String nonceText = server.header("X-Paper-OTA-Nonce");
  String digestText = server.header("X-Paper-OTA-Digest");
  String proofText = server.header("X-Paper-OTA-Proof");
  String deviceText = server.header("X-Paper-OTA-Device");
  String target = server.header("X-Paper-OTA-Target");
  String model = server.header("X-Paper-OTA-Model");
  String hardware = server.header("X-Paper-OTA-Hardware");
  String protocol = server.header("X-Paper-OTA-Protocol");
  String layout = server.header("X-Paper-OTA-Layout");
  if (!hadLiveNonce || !decodeHex(nonceText, suppliedNonce, sizeof(suppliedNonce)) ||
      !constantTimeEqual(suppliedNonce, otaNonceValue, sizeof(suppliedNonce))) {
    recordOtaProofFailure(); otaUpload.error = "ota_nonce_expired_or_replayed"; return false;
  }
  if (deviceText != deviceIdentity() || model != BOARD_MODEL_SLUG ||
      hardware != BOARD_HARDWARE_REVISION || protocol != String(PAPER_AGENT_OTA_PROTOCOL) ||
      layout != PAPER_AGENT_LAYOUT_ID || !paper::ota::validTargetSemver(target.c_str(), target.length()) ||
      paper::ota::compareTargetSemver(target.c_str(), PAPER_AGENT_FIRMWARE_REVISION) <= 0 ||
      !decodeHex(digestText, suppliedDigest, sizeof(suppliedDigest)) ||
      !decodeHex(proofText, suppliedProof, sizeof(suppliedProof))) {
    recordOtaProofFailure(); otaUpload.error = "ota_target_or_proof_fields_invalid"; return false;
  }

  String keyHex = normalizedHex64(preferenceString("ota_key"));
  uint8_t key[32], ownMac[6];
  if (!decodeHex(keyHex, key, sizeof(key))) {
    recordOtaProofFailure(); otaUpload.error = "ota_key_not_provisioned"; return false;
  }
  if (!deviceMacBytes(ownMac)) {
    recordOtaProofFailure(); otaUpload.error = "ota_identity_unavailable"; return false;
  }
  uint8_t canonical[256], expectedProof[32]; size_t canonicalSize = 0;
  if (!paper::ota::encodeCanonicalMessage(suppliedNonce, suppliedDigest, ownMac,
          model.c_str(), model.length(), hardware.c_str(), hardware.length(),
          target.c_str(), target.length(), layout.c_str(), layout.length(),
          canonical, sizeof(canonical), canonicalSize)) {
    recordOtaProofFailure(); otaUpload.error = "ota_canonical_message_invalid"; return false;
  }
  const mbedtls_md_info_t* md = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
  if (!md || mbedtls_md_hmac(md, key, sizeof(key), canonical, canonicalSize, expectedProof) != 0 ||
      !constantTimeEqual(suppliedProof, expectedProof, sizeof(expectedProof))) {
    memset(key, 0, sizeof(key)); memset(expectedProof, 0, sizeof(expectedProof));
    recordOtaProofFailure(); otaUpload.error = "ota_proof_invalid"; return false;
  }
  memset(key, 0, sizeof(key)); memset(expectedProof, 0, sizeof(expectedProof));
  clearOtaFailureState();

  size_t declaredSize = 0, contentSize = 0;
  if (!parseDecimalSize(server.header("X-Paper-OTA-Size"), PAPER_AGENT_APP_CAPACITY_BYTES, declaredSize) ||
      !parseDecimalSize(server.header("Content-Length"), PAPER_AGENT_APP_CAPACITY_BYTES, contentSize) ||
      declaredSize == 0 || declaredSize != contentSize ||
      !server.header("Content-Type").startsWith("application/octet-stream")) {
    otaUpload.error = "ota_image_size_or_content_type_invalid"; return false;
  }
  otaUpload.partition = esp_ota_get_next_update_partition(nullptr);
  const esp_partition_t* running = esp_ota_get_running_partition();
  if (!otaUpload.partition || !running || otaUpload.partition == running ||
      otaUpload.partition->type != ESP_PARTITION_TYPE_APP ||
      otaUpload.partition->size < declaredSize || otaUpload.partition->size > PAPER_AGENT_APP_CAPACITY_BYTES) {
    otaUpload.error = "ota_inactive_slot_unavailable"; return false;
  }
  if (esp_ota_begin(otaUpload.partition, declaredSize, &otaUpload.handle) != ESP_OK) {
    otaUpload.error = "ota_inactive_slot_begin_failed"; return false;
  }
  otaUpload.handleActive = true; otaUpload.expectedSize = declaredSize;
  memcpy(otaUpload.expectedDigest, suppliedDigest, sizeof(suppliedDigest));
  mbedtls_sha256_init(&otaUpload.sha); otaUpload.shaInitialized = true;
#if MBEDTLS_VERSION_MAJOR >= 3
  if (mbedtls_sha256_starts(&otaUpload.sha, 0) != 0) {
#else
  if (mbedtls_sha256_starts_ret(&otaUpload.sha, 0) != 0) {
#endif
    esp_ota_abort(otaUpload.handle); otaUpload.handleActive = false;
    otaUpload.error = "ota_hash_initialization_failed"; return false;
  }
  return true;
}
void abortOtaUpload(const char* reason) {
  if (otaUpload.handleActive) {
    esp_ota_abort(otaUpload.handle); otaUpload.handleActive = false;
  }
  otaUpload.completed = false; otaUpload.error = reason;
  if (otaUpload.shaInitialized) { mbedtls_sha256_free(&otaUpload.sha); otaUpload.shaInitialized = false; }
}
void readOtaBody() {
  HTTPRaw& raw = server.raw();
  if (raw.status == RAW_START) {
    abortOtaUpload("ota_request_not_started");
    otaUpload.error = ""; otaUpload.receivedSize = 0; otaUpload.expectedSize = 0;
    otaUpload.completed = false; otaUpload.partition = nullptr;
    beginOtaUpload();
  } else if (raw.status == RAW_WRITE) {
    if (!otaUpload.handleActive || otaUpload.error.length()) return;
    if (raw.currentSize > otaUpload.expectedSize - otaUpload.receivedSize) {
      abortOtaUpload("ota_image_size_overflow"); return;
    }
    if (esp_ota_write(otaUpload.handle, raw.buf, raw.currentSize) != ESP_OK) {
      abortOtaUpload("ota_flash_write_failed"); return;
    }
#if MBEDTLS_VERSION_MAJOR >= 3
    int hashResult = mbedtls_sha256_update(&otaUpload.sha, raw.buf, raw.currentSize);
#else
    int hashResult = mbedtls_sha256_update_ret(&otaUpload.sha, raw.buf, raw.currentSize);
#endif
    if (hashResult != 0) { abortOtaUpload("ota_hash_update_failed"); return; }
    otaUpload.receivedSize += raw.currentSize;
  } else if (raw.status == RAW_END) {
    if (!otaUpload.handleActive || otaUpload.error.length()) return;
    uint8_t actualDigest[32];
#if MBEDTLS_VERSION_MAJOR >= 3
    int hashResult = mbedtls_sha256_finish(&otaUpload.sha, actualDigest);
#else
    int hashResult = mbedtls_sha256_finish_ret(&otaUpload.sha, actualDigest);
#endif
    mbedtls_sha256_free(&otaUpload.sha); otaUpload.shaInitialized = false;
    if (hashResult != 0 || otaUpload.receivedSize != otaUpload.expectedSize ||
        !constantTimeEqual(actualDigest, otaUpload.expectedDigest, sizeof(actualDigest))) {
      abortOtaUpload("ota_image_digest_or_size_mismatch"); return;
    }
    if (esp_ota_end(otaUpload.handle) != ESP_OK) {
      otaUpload.handleActive = false; otaUpload.error = "ota_image_validation_failed"; return;
    }
    otaUpload.handleActive = false;
    if (esp_ota_set_boot_partition(otaUpload.partition) != ESP_OK) {
      otaUpload.error = "ota_boot_partition_selection_failed"; return;
    }
    otaUpload.completed = true;
  } else if (raw.status == RAW_ABORTED) {
    abortOtaUpload("ota_transfer_interrupted");
  }
}
void finishOtaUpload() {
  if (otaUpload.error.length()) {
    int code = otaUpload.error == "invalid_api_token" ? 401 :
               otaUpload.error == "ota_rate_limited" ? 429 :
               otaUpload.error == "ota_nonce_expired_or_replayed" ? 409 :
               otaUpload.error.indexOf("proof") >= 0 ? 401 :
               otaUpload.error.indexOf("size") >= 0 ? 413 : 409;
    errorReply(code, otaUpload.error); return;
  }
  if (!otaUpload.completed) { errorReply(400, "ota_transfer_incomplete"); return; }
  JsonDocument d; d["accepted"] = true; d["rebooting"] = true; d["reboot_after_ms"] = 1800;
  String body; serializeJson(d, body); reply(202, body);
  restartPending = true; restartAt = millis() + 1800;
}
void confirmOta() {
  if (!otaPendingVerify || !otaPendingHealthPassed) { errorReply(409, "ota_not_pending_confirmation"); return; }
  if (!pendingOtaLocalHealth()) { rejectPendingOta(); return; }
  if (otaConfirmSecondsRemaining() < 30) { errorReply(409, "ota_confirmation_window_too_short"); return; }
  if (esp_ota_mark_app_valid_cancel_rollback() != ESP_OK) { errorReply(500, "ota_mark_valid_failed"); return; }
  otaPendingVerify = false;
  reply(200, "{\"confirmed\":true}");
}

bool fromSetupAccessPoint() {
  if (!provisioningMode || !(WiFi.getMode() & WIFI_AP)) return false;
  WiFiClient client = server.client();
  IPAddress remote = client.remoteIP();
  IPAddress local = client.localIP();
  return remote[0] == 192 && remote[1] == 168 && remote[2] == 4 && local == IPAddress(192,168,4,1);
}

bool safeWifiText(const String& value) {
  for (size_t i = 0; i < value.length(); ++i) {
    uint8_t c = uint8_t(value[i]);
    if (c == 0 || c == '\r' || c == '\n') return false;
  }
  return true;
}

void wifiNetworks() {
  if (!fromSetupAccessPoint()) { errorReply(403,"Wi-Fi setup is available only through the setup access point"); return; }
  WiFi.scanDelete();
  int16_t found = WiFi.scanNetworks(false,true);
  if (found < 0) { errorReply(503,"Network scan failed; try again"); return; }
  JsonDocument d;
  JsonArray networks = d["networks"].to<JsonArray>();
  for (int16_t i = 0; i < found && networks.size() < 32; ++i) {
    String ssid = WiFi.SSID(i);
    if (!ssid.length()) continue;
    bool duplicate = false;
    for (JsonObject item : networks) {
      const char* existing = item["ssid"] | "";
      if (ssid == existing) { duplicate = true; break; }
    }
    if (duplicate) continue;
    JsonObject item = networks.add<JsonObject>();
    item["ssid"] = ssid;
    item["rssi"] = WiFi.RSSI(i);
    item["secure"] = WiFi.encryptionType(i) != WIFI_AUTH_OPEN;
  }
  WiFi.scanDelete();
  d["count"] = networks.size();
  String body; serializeJson(d,body); reply(200,body);
}

void saveWifiConfig() {
  if (!fromSetupAccessPoint()) { errorReply(403,"Wi-Fi setup is available only through the setup access point"); return; }
  JsonDocument d;
  if (!readJson(d) || !d["ssid"].is<const char*>() || !d["password"].is<const char*>()) {
    errorReply(400,"Expected JSON with ssid and password strings"); return;
  }
  String ssid = d["ssid"].as<String>();
  String password = d["password"].as<String>();
  if (!paper::validWifiCredentials(ssid.length(),password.length()) || !safeWifiText(ssid) || !safeWifiText(password)) {
    errorReply(400,"Network name must be 1–32 bytes; password must be empty or 8–63 bytes"); return;
  }
  if (!prefs.putString("wifi_ssid",ssid) || !prefs.putString("wifi_password",password)) {
    errorReply(500,"Could not save Wi-Fi settings in nonvolatile storage"); return;
  }
  wifiConfigured = true;
  WiFi.setAutoReconnect(true);
  WiFi.mode(WIFI_AP_STA);
  WiFi.begin(ssid.c_str(),password.c_str());
  password = "";
  uint32_t started = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - started < paper::WIFI_CONNECT_TIMEOUT_MS) delay(100);
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("Saved Wi-Fi did not connect; setup access point remains available");
    errorReply(422,"Could not join that network. Settings were saved and the setup access point remains available; check the name/password and try again.");
    return;
  }
  restartPending = true;
  restartAt = millis() + paper::WIFI_RESTART_DELAY_MS;
  reply(200,"{\"saved\":true,\"connected\":true,\"restarting\":true}");
}

void displayWorker(void*) {
  FrameJob job;
  for (;;) {
    if (xQueueReceive(jobs, &job, portMAX_DELAY) != pdTRUE) continue;
    screen.timeout = false;
#ifdef TRMNL_OG
    Serial.println("Panel update starting");
#endif
    screen.show(pendingFrame);
#ifdef TRMNL_OG
    Serial.printf("Panel update returned; timeout=%s\n", screen.timeout ? "yes" : "no");
#endif
    displayFailed = screen.timeout;
#ifdef TRMNL_OG
    if (screen.timeout) lastError = "UC8179 panel BUSY timeout";
#endif
    xSemaphoreTake(frameLock, portMAX_DELAY);
    if (!screen.timeout) {
      memcpy(front, pendingFrame, FRAME_SIZE);
    }
    completed = job.id;
    if(screen.timeout)failedJob=job.id;
    xSemaphoreGive(frameLock);
    Serial.printf("Display job %lu: %s\n", (unsigned long)job.id, screen.timeout ? "panel timeout" : "done");
    displayBusy = false;
  }
}
bool enqueueFrame(const uint8_t* data, uint32_t& id) {
  if (displayBusy) { lastError = "Screen is updating; retry after it finishes"; return false; }
  displayBusy = true;
  memcpy(pendingFrame, data, FRAME_SIZE);
  FrameJob job; job.id = nextJob++;
  if (xQueueSend(jobs, &job, 0) != pdTRUE) { displayBusy = false; lastError = "Display queue is full"; return false; }
  id = accepted = job.id; return true;
}
bool number(JsonVariantConst value, int low, int high) { return value.is<int>() && value.as<int>() >= low && value.as<int>() <= high; }
bool validPoint(JsonObjectConst o, const char* x, const char* y) {
  return number(o[x], -500, 1300) && number(o[y], -500, 980);
}
bool validColor(JsonVariantConst v) {
  if (number(v,0,1)) return true;
  if (!v.is<const char*>()) return false;
  String color=v.as<String>(); color.toLowerCase();
  return color=="black" || color=="white" || color=="#000000" || color=="#ffffff";
}
int ink(JsonVariantConst v, int fallback) {
  if (v.isNull()) return fallback;
  if (v.is<int>()) return v.as<int>();
  String color=v.as<String>(); color.toLowerCase();
  return color=="black" || color=="#000000" ? 1 : 0;
}
bool renderJson(const uint8_t* data, size_t len, uint32_t& id) {
  if (len > MAX_JSON_BODY) { lastError = "JSON exceeds 8192 bytes"; return false; }
  JsonDocument doc;
  if (deserializeJson(doc, data, len) || !doc.is<JsonObject>()) { lastError = "Expected a JSON object"; return false; }
  if (!doc["action"].isNull()) {
    lastError = "Display commands cannot change Wi-Fi settings; use the setup access point"; return false;
  }
  bool hasText = doc["text"].is<const char*>();
  bool hasOps = doc["ops"].is<JsonArray>();
  bool clear = doc["clear"] | true;
  if ((!hasText && !hasOps && !doc["clear"].is<bool>()) || (doc["text"].isNull() == false && !hasText)) { lastError = "Supply text, ops, or clear"; return false; }
  if (!doc["clear"].isNull() && !doc["clear"].is<bool>()) { lastError = "clear must be true or false"; return false; }
  if (!doc["ops"].isNull() && !hasOps) { lastError = "ops must be an array"; return false; }
  if ((!doc["size"].isNull() && !number(doc["size"],1,8)) ||
      (!doc["x"].isNull() && !number(doc["x"],-500,1300)) ||
      (!doc["y"].isNull() && !number(doc["y"],-500,980)) ||
      (!doc["wrap"].isNull() && !doc["wrap"].is<bool>()) ||
      (!doc["color"].isNull() && !validColor(doc["color"])) ||
      (!doc["background"].isNull() && !validColor(doc["background"]))) {
    lastError="Invalid text settings: size 1..8, integer x/y, boolean wrap, black/white colors"; return false;
  }
  if (hasText && strlen(doc["text"])>2000) { lastError="Text is limited to 2000 bytes"; return false; }
  JsonArrayConst ops = doc["ops"].as<JsonArrayConst>();
  if (ops.size() > 100) { lastError = "At most 100 drawing operations"; return false; }
  // Validate every operation before touching the canvas or physical display.
  for (JsonObjectConst o : ops) {
    String type = o["type"] | "";
    bool valid = validPoint(o, "x", "y") && (o["color"].isNull() || validColor(o["color"]));
    if (type == "text") valid &= o["text"].is<const char*>() && (o["size"].isNull() || number(o["size"], 1, 8)) && (o["wrap"].isNull() || o["wrap"].is<bool>());
    else if (type == "line") valid &= validPoint(o, "x2", "y2");
    else if (type == "rect") valid &= number(o["w"], 1, 800) && number(o["h"], 1, 480) && (o["fill"].isNull() || o["fill"].is<bool>());
    else if (type == "circle") valid &= number(o["r"], 1, 480) && (o["fill"].isNull() || o["fill"].is<bool>());
    else if (type != "pixel") valid = false;
    if (!valid) { lastError = "Invalid drawing operation: " + type; return false; }
  }
  if (displayBusy) { lastError = "Screen is updating; retry after it finishes"; return false; }
  int colorDefault=ink(doc["color"],1);
  bool wrapDefault=doc["wrap"] | true;
  if (clear) canvas.fillScreen(ink(doc["background"],0));
  else { xSemaphoreTake(frameLock, portMAX_DELAY); memcpy(canvas.getBuffer(), front, FRAME_SIZE); xSemaphoreGive(frameLock); }
  canvas.setTextWrap(wrapDefault); canvas.setFont(nullptr);
  if (hasText) { canvas.setTextSize(doc["size"] | 2); canvas.setTextColor(colorDefault); canvas.setCursor(doc["x"] | 4,doc["y"] | 4); canvas.print(doc["text"].as<const char*>()); }
  for (JsonObjectConst o : ops) {
    String type = o["type"].as<String>(); int x = o["x"], y = o["y"], color = ink(o["color"],colorDefault);
    if (type == "text") { canvas.setTextWrap(o["wrap"] | wrapDefault); canvas.setTextSize(o["size"] | (doc["size"] | 1)); canvas.setTextColor(color); canvas.setCursor(x,y); canvas.print(o["text"].as<const char*>()); }
    else if (type == "line") canvas.drawLine(x,y,o["x2"],o["y2"],color);
    else if (type == "rect") { if (o["fill"] | false) canvas.fillRect(x,y,o["w"],o["h"],color); else canvas.drawRect(x,y,o["w"],o["h"],color); }
    else if (type == "circle") { if (o["fill"] | false) canvas.fillCircle(x,y,o["r"],color); else canvas.drawCircle(x,y,o["r"],color); }
    else canvas.drawPixel(x,y,color);
  }
  return enqueueFrame(canvas.getBuffer(), id);
}

void status() {
  JsonDocument d;
  d["device"] = hostname; d["width"] = WIDTH; d["height"] = HEIGHT;
  d["frame_bytes"] = FRAME_SIZE; d["firmware"] = PAPER_AGENT_FIRMWARE_REVISION;
  d["firmware_revision"] = PAPER_AGENT_FIRMWARE_REVISION;
  d["board_model"] = BOARD_MODEL; d["model_slug"] = BOARD_MODEL_SLUG;
  d["hardware_revision"] = BOARD_HARDWARE_REVISION; d["device_id"] = deviceIdentity();
  d["ota_protocol"] = PAPER_AGENT_OTA_PROTOCOL; d["layout_id"] = PAPER_AGENT_LAYOUT_ID;
  d["app_capacity"] = PAPER_AGENT_APP_CAPACITY_BYTES;
  d["ota_pending"] = otaPendingVerify;
  d["ota_confirm_seconds_remaining"] = otaConfirmSecondsRemaining();
  d["ota_health_passed"] = otaPendingHealthPassed;
#if defined(TRMNL_OG)
  d["panel_setup"] = 502;
  d["panel_driver"] = "Seeed_GFX UC8179";
  d["panel_initialized"] = !screen.initFailed;
  d["panel_ready"] = screen.ready() && !displayFailed;
#elif !defined(WIRELESS_TRACKER)
  d["panel_revision"] = PAPER_REVISION;
#endif
  bool connected = WiFi.status() == WL_CONNECTED;
  bool apActive = bool(WiFi.getMode() & WIFI_AP) && WiFi.softAPIP() != IPAddress(0,0,0,0);
  d["ssid_configured"] = wifiConfigured; d["connected"] = connected;
  d["provisioning_mode"] = provisioningMode;
  d["ip"] = connected ? WiFi.localIP().toString() : (apActive ? WiFi.softAPIP().toString() : "0.0.0.0");
  d["hotspot"] = apName; d["hotspot_ip"] = "192.168.4.1";
  d["mac"] = WiFi.macAddress(); d["hotspot_mac"] = WiFi.softAPmacAddress();
  d["url"] = "http://" + hostname + ".local/"; d["http_port"] = 80;
  d["last_dhcp_ip"] = preferenceString("last_ip");
#ifdef CONFIG_LWIP_DHCP_RESTORE_LAST_IP
  d["dhcp_restore_last_ip"] = bool(CONFIG_LWIP_DHCP_RESTORE_LAST_IP);
#else
  d["dhcp_restore_last_ip"] = false;
#endif
  d["busy"] = displayBusy; d["display_error"] = displayFailed; d["accepted_job"] = accepted; d["completed_job"] = completed; d["failed_job"] = failedJob;
  d["power_mode"] = "online"; d["cpu_mhz"] = getCpuFrequencyMhz();
  d["uptime_seconds"] = uptimeMs()/1000;
  d["hotspot_active"] = apActive; d["hotspot_clients"] = WiFi.softAPgetStationNum();
  d["wifi_shutdown_allowed"] = false;
  d["wifi_power_save_result"] = powerSaveResult; d["wifi_power_save_note"] = "Current draw is unmeasured";
  d["last_command_error"] = lastError;
  d["lora_enabled"] = false;
  String out; serializeJson(d,out); reply(200,out);
}
void acceptedReply(uint32_t id) { reply(202, "{\"accepted\":true,\"job\":" + String(id) + "}"); }
void routes() {
  const char* headers[] = {
    "Content-Type", "Authorization", "Content-Length",
    "X-Paper-OTA-Nonce", "X-Paper-OTA-Device", "X-Paper-OTA-Digest",
    "X-Paper-OTA-Target", "X-Paper-OTA-Model", "X-Paper-OTA-Hardware",
    "X-Paper-OTA-Protocol", "X-Paper-OTA-Layout", "X-Paper-OTA-Proof",
    "X-Paper-OTA-Size"
  };
  server.collectHeaders(headers, sizeof(headers) / sizeof(headers[0]));
  server.on("/",HTTP_GET, [] {
    if (provisioningMode) server.send_P(200,"text/html; charset=utf-8",WIFI_SETUP_UI);
    else server.send_P(200,"text/html; charset=utf-8",WEB_UI);
  });
  server.on("/setup/networks",HTTP_GET,wifiNetworks);
  server.on("/setup/connect",HTTP_POST,saveWifiConfig,readHttpBody);
  server.on("/api",HTTP_GET, [] { server.send_P(200,"text/html; charset=utf-8", API_DOCS); });
  apiRoute("/api/status",HTTP_GET,status);
  apiRoute("/api/ota/challenge",HTTP_GET,otaChallenge);
  apiRoute("/api/ota",HTTP_POST,finishOtaUpload,readOtaBody);
  apiRoute("/api/ota/confirm",HTTP_POST,confirmOta);
  apiRoute("/api/frame",HTTP_GET, [] {
    xSemaphoreTake(frameLock,portMAX_DELAY);
    memcpy(httpBody,front,FRAME_SIZE);
    xSemaphoreGive(frameLock);
    server.sendHeader("Cache-Control","no-store"); server.setContentLength(FRAME_SIZE);
    server.send(200,"application/octet-stream", ""); server.sendContent((const char*)httpBody,FRAME_SIZE);
  });
  apiRoute("/api/frame",HTTP_POST, [] {
    uint32_t id;
    if (!httpComplete || httpOverflow || httpSize!=FRAME_SIZE) { errorReply(400,"Expected exactly "+String(FRAME_SIZE)+" bytes; see /api/status for screen dimensions"); return; }
    if (!enqueueFrame(httpBody,id)) errorReply(409,lastError); else acceptedReply(id);
  },readHttpBody);
  apiRoute("/api/display",HTTP_POST, [] {
    uint32_t id;
    if (!httpComplete || httpOverflow) { errorReply(400,"Expected a raw JSON body of at most 8192 bytes"); return; }
    if (!renderJson(httpBody,httpSize,id)) errorReply(displayBusy?409:400,lastError); else acceptedReply(id);
  },readHttpBody);
  apiRoute("/api/power",HTTP_POST, [] {
    JsonDocument d;
    if (!readJson(d)) { errorReply(400,"Expected JSON with mode=online"); return; }
    String mode=d["mode"]|"";
    if (mode=="online") reply(200,"{\"mode\":\"online\",\"station_shutdown_allowed\":false}");
    else errorReply(403,"Wi-Fi shutdown is disabled; use the setup access point to configure a network");
  },readHttpBody);
  server.onNotFound([] {
    if (server.uri().startsWith("/api/")) {
      if (!authorizedRequest()) { errorReply(401,"Missing or invalid bearer token"); return; }
      errorReply(404,"Unknown API endpoint"); return;
    }
    if (fromSetupAccessPoint()) server.send_P(200,"text/html; charset=utf-8",WIFI_SETUP_UI);
    else errorReply(404,"Not found; open / for the display controls");
  });
}

bool startSetupAccessPoint() {
  WiFi.mode(WIFI_AP_STA);
  WiFi.softAPConfig(IPAddress(192,168,4,1),IPAddress(192,168,4,1),IPAddress(255,255,255,0));
  provisioningMode = WiFi.softAP(apName.c_str(),apPassword.c_str(),1,false,4);
  if (!provisioningMode) return false;
  dns.start(53,"*",WiFi.softAPIP());
  Serial.printf("Setup access point: %s  http://192.168.4.1/\n",apName.c_str());
  return true;
}

void startWifi() {
  WiFi.persistent(false);
  WiFi.setHostname(hostname.c_str());
  WiFi.setAutoReconnect(true);
  String ssid = preferenceString("wifi_ssid");
  String password = preferenceString("wifi_password");
  wifiConfigured = ssid.length() > 0 && !provisionRecoveryFailed;
  if (wifiConfigured && paper::validWifiCredentials(ssid.length(),password.length()) && safeWifiText(ssid) && safeWifiText(password)) {
    WiFi.mode(WIFI_STA);
    WiFi.begin(ssid.c_str(),password.c_str());
    uint32_t started = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - started < paper::WIFI_CONNECT_TIMEOUT_MS) delay(100);
  }
  password = "";
  if (paper::shouldStartSetupAp(wifiConfigured,WiFi.status() == WL_CONNECTED)) {
    Serial.println(wifiConfigured ? "Saved Wi-Fi did not connect; starting setup access point" : "No saved Wi-Fi; starting setup access point");
    if (!startSetupAccessPoint()) Serial.println("Could not start the setup access point");
  } else {
    provisioningMode = false;
    stationLostAt = 0;
    Serial.printf("Wi-Fi connected: http://%s/\n",WiFi.localIP().toString().c_str());
  }
  WiFi.setSleep(true); powerSaveResult=esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
  server.begin();
  apiServerStarted = true;
  if (MDNS.begin(hostname.c_str())) MDNS.addService("http","tcp",80);
  wifiRetryAt=millis();
}
void setup() {
  Serial.begin(115200);
#ifndef TRMNL_OG
  // Assert the Heltec SX1262's active-low reset before starting Wi-Fi.
  pinMode(12,OUTPUT); digitalWrite(12,LOW);
  pinMode(18,OUTPUT); digitalWrite(18,LOW); pinMode(0,INPUT_PULLUP);
#endif
  Serial.printf("%s Agent, based on the MIT-licensed Wireless Paper API by Ramazan Yavuz. Provided as is, without warranty; you accept all risk from installation and use.\n", BOARD_MODEL);
  if (!canvas.allocate() ||
      (front = allocateFrameBuffer(FRAME_SIZE)) == nullptr ||
      (pendingFrame = allocateFrameBuffer(FRAME_SIZE)) == nullptr ||
      (httpBody = allocateFrameBuffer(MAX_BODY)) == nullptr) {
    Serial.printf("Framebuffer allocation failed; need %u bytes of frame buffers.\n",
                  unsigned(FRAME_SIZE * 3 + MAX_BODY));
    while (true) delay(1000);
  }
#ifdef TRMNL_OG
  Serial.println("TRMNL frame buffers allocated");
#endif
  uint64_t mac=ESP.getEfuseMac(); char suffix[5]; snprintf(suffix,sizeof(suffix),"%04X",unsigned((mac>>32)&0xffff));
  apName=String(AP_PREFIX)+suffix; hostname=String(HOST_PREFIX)+suffix; hostname.toLowerCase();
  prefs.begin("paper",false);
  initOtaSecurityState();
  inspectPendingOta();
  provisionRecoveryFailed = !applyProvisioningStage();
  if (provisionRecoveryFailed) Serial.println("Could not recover staged provisioning settings; setup access point remains available");
  apiToken=normalizedHex64(preferenceString("api_token"));
  if(!apiToken.length()) { apiToken=randomHex64(); if (!prefs.putString("api_token",apiToken)) Serial.println("Could not save API token"); }
  String stagedApiToken = normalizedHex64(preferenceString("api_next"));
  if (stagedApiToken.length() && stagedApiToken == apiToken) prefs.remove("api_next");
  apPassword=preferenceString("setup_password");
  bool setupPasswordValid=apPassword.length()==20;
  for(size_t i=0;setupPasswordValid && i<apPassword.length();++i)
    setupPasswordValid=(apPassword[i]>='0'&&apPassword[i]<='9')||(apPassword[i]>='a'&&apPassword[i]<='f');
  if(!setupPasswordValid){
    static const char hex[]="0123456789abcdef";apPassword="";apPassword.reserve(20);
    for(int i=0;i<10;++i){uint8_t value=uint8_t(esp_random());apPassword+=hex[value>>4];apPassword+=hex[value&15];}
    if(!prefs.putString("setup_password",apPassword)) Serial.println("Could not save setup access point password");
  }
  frameLock=xSemaphoreCreateMutex(); jobs=xQueueCreate(1,sizeof(FrameJob));
  if (!frameLock || !jobs) { Serial.println("Could not allocate display synchronization objects"); while (true) delay(1000); }
#ifdef TRMNL_OG
  Serial.println("Panel initialization starting");
#endif
  screen.begin();
#ifdef TRMNL_OG
  Serial.println("Panel initialization returned");
#endif
  xTaskCreatePinnedToCore(displayWorker,"screen",8192,nullptr,1,nullptr,1);
  routes(); startWifi();
  JsonDocument banner;
#ifdef TRMNL_OG
  // Make first boot unmistakable on the 800x480 panel. The previous compact
  // text splash occupied only a small corner and could look like a blank
  // factory image from normal viewing distance.
  banner["clear"] = true;
  JsonArray splash = banner["ops"].to<JsonArray>();
  JsonObject header = splash.add<JsonObject>();
  header["type"] = "rect"; header["x"] = 0; header["y"] = 0;
  header["w"] = 800; header["h"] = 72; header["fill"] = true; header["color"] = "black";
  JsonObject title = splash.add<JsonObject>();
  title["type"] = "text"; title["x"] = 28; title["y"] = 18;
  title["text"] = "PAPER AGENT READY"; title["size"] = 3; title["color"] = "white";
  if (provisioningMode) {
    JsonObject state = splash.add<JsonObject>();
    state["type"] = "text"; state["x"] = 30; state["y"] = 112;
    state["text"] = "WI-FI SETUP REQUIRED"; state["size"] = 3;
    JsonObject ssid = splash.add<JsonObject>();
    ssid["type"] = "text"; ssid["x"] = 30; ssid["y"] = 178;
    ssid["text"] = String("Connect to: ") + apName; ssid["size"] = 2;
    JsonObject password = splash.add<JsonObject>();
    password["type"] = "text"; password["x"] = 30; password["y"] = 222;
    password["text"] = String("Password: ") + apPassword; password["size"] = 2;
    JsonObject address = splash.add<JsonObject>();
    address["type"] = "text"; address["x"] = 30; address["y"] = 278;
    address["text"] = "Open http://192.168.4.1"; address["size"] = 3;
    JsonObject rule = splash.add<JsonObject>();
    rule["type"] = "line"; rule["x"] = 30; rule["y"] = 340;
    rule["x2"] = 770; rule["y2"] = 340;
    JsonObject note = splash.add<JsonObject>();
    note["type"] = "text"; note["x"] = 30; note["y"] = 370;
    note["text"] = "Then send a frame from the local agent service."; note["size"] = 2;
  } else {
    JsonObject state = splash.add<JsonObject>();
    state["type"] = "text"; state["x"] = 30; state["y"] = 130;
    state["text"] = "DISPLAY IS ONLINE"; state["size"] = 3;
    JsonObject address = splash.add<JsonObject>();
    address["type"] = "text"; address["x"] = 30; address["y"] = 190;
    address["text"] = String("http://") + WiFi.localIP().toString() + "/";
    address["size"] = 2;
    JsonObject model = splash.add<JsonObject>();
    model["type"] = "text"; model["x"] = 30; model["y"] = 240;
    model["text"] = BOARD_MODEL; model["size"] = 2;
    JsonObject note = splash.add<JsonObject>();
    note["type"] = "text"; note["x"] = 30; note["y"] = 300;
    note["text"] = "Ready to receive agent updates."; note["size"] = 3;
  }
#else
  // Use per-line text sizes so the model name stays on one line on the
  // 250x122 Heltec panel. The header and divider add a little structure
  // without crowding the network details.
  banner["clear"] = true;
  JsonArray splash = banner["ops"].to<JsonArray>();
  JsonObject border = splash.add<JsonObject>();
  border["type"] = "rect"; border["x"] = 0; border["y"] = 0;
  border["w"] = 250; border["h"] = 122; border["color"] = "black";
  JsonObject header = splash.add<JsonObject>();
  header["type"] = "rect"; header["x"] = 1; header["y"] = 1;
  header["w"] = 248; header["h"] = 22; header["fill"] = true; header["color"] = "black";
  JsonObject title = splash.add<JsonObject>();
  title["type"] = "text"; title["x"] = 8; title["y"] = 7;
  title["text"] = provisioningMode ? "WI-FI SETUP" : "HELTEC PAPER";
  title["size"] = 2; title["color"] = "white"; title["wrap"] = false;
  if (provisioningMode) {
    JsonObject state = splash.add<JsonObject>();
    state["type"] = "text"; state["x"] = 8; state["y"] = 33;
    state["text"] = "Use these setup details"; state["size"] = 1; state["wrap"] = false;
    JsonObject ssid = splash.add<JsonObject>();
    ssid["type"] = "text"; ssid["x"] = 8; ssid["y"] = 49;
    ssid["text"] = String("Network: ") + apName; ssid["size"] = 1; ssid["wrap"] = false;
    JsonObject password = splash.add<JsonObject>();
    password["type"] = "text"; password["x"] = 8; password["y"] = 65;
    password["text"] = String("Password: ") + apPassword; password["size"] = 1; password["wrap"] = false;
    JsonObject address = splash.add<JsonObject>();
    address["type"] = "text"; address["x"] = 8; address["y"] = 82;
    address["text"] = "Open http://192.168.4.1"; address["size"] = 1; address["wrap"] = false;
    JsonObject rule = splash.add<JsonObject>();
    rule["type"] = "line"; rule["x"] = 8; rule["y"] = 99;
    rule["x2"] = 242; rule["y2"] = 99;
    JsonObject note = splash.add<JsonObject>();
    note["type"] = "text"; note["x"] = 8; note["y"] = 104;
    note["text"] = "Setup access point"; note["size"] = 1; note["wrap"] = false;
  } else {
    JsonObject state = splash.add<JsonObject>();
    state["type"] = "text"; state["x"] = 8; state["y"] = 32;
    state["text"] = "Connected to Wi-Fi"; state["size"] = 1; state["wrap"] = false;
    JsonObject address = splash.add<JsonObject>();
    address["type"] = "text"; address["x"] = 8; address["y"] = 47;
    address["text"] = WiFi.localIP().toString(); address["size"] = 2; address["wrap"] = false;
    JsonObject rule = splash.add<JsonObject>();
    rule["type"] = "line"; rule["x"] = 8; rule["y"] = 73;
    rule["x2"] = 242; rule["y2"] = 73;
    JsonObject model = splash.add<JsonObject>();
    model["type"] = "text"; model["x"] = 8; model["y"] = 80;
    model["text"] = BOARD_MODEL; model["size"] = 1; model["wrap"] = false;
    JsonObject note = splash.add<JsonObject>();
    note["type"] = "text"; note["x"] = 8; note["y"] = 101;
    note["text"] = "Ready for agent updates"; note["size"] = 1; note["wrap"] = false;
  }
#endif
  String boot;serializeJson(banner,boot);uint32_t bootJob;
  renderJson((const uint8_t*)boot.c_str(),boot.length(),bootJob);
  bootSplashJob = bootJob;
  Serial.println("Display agent ready. Radio functions are disabled.");
}
void loop() {
  pollUsbCommands();
  if (provisioningMode) dns.processNextRequest();
  server.handleClient();
  tickPendingOta();
  if (restartPending && int32_t(millis()-restartAt) >= 0) ESP.restart();
  static bool wasConnected=false;
  bool connected=WiFi.status()==WL_CONNECTED;
  if (connected && !wasConnected) {
    String ip=WiFi.localIP().toString();
    if (preferenceString("last_ip")!=ip) prefs.putString("last_ip",ip);
    Serial.printf("Wi-Fi connected: http://%s/\n",ip.c_str());
    stationLostAt=0;
    if (provisioningMode && wifiConfigured && !restartPending && !otaPendingVerify) {
      restartPending=true;
      restartAt=millis()+paper::WIFI_RESTART_DELAY_MS;
    }
  }
  if (!connected && wasConnected) stationLostAt=millis();
  if (!connected && wifiConfigured && !provisioningMode && stationLostAt && millis()-stationLostAt >= paper::WIFI_RETRY_FALLBACK_MS) {
    Serial.println("Saved Wi-Fi remains unavailable; starting setup access point");
    if (!startSetupAccessPoint()) Serial.println("Could not start the setup access point");
  }
  if (!connected && wifiConfigured && millis()-wifiRetryAt >= 10000) {
    wifiRetryAt=millis();
    WiFi.reconnect();
  }
  wasConnected=connected;
  delay(5);
}
