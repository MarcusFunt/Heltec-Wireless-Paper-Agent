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
#include <esp_heap_caps.h>
#include <stdlib.h>
#include "protocol.h"
#include "wifi_policy.h"
#include "wifi_setup.h"
#include "web_ui.h"
#include "api_docs.h"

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
int powerSaveResult = 0;
uint8_t* httpBody = nullptr;
size_t httpSize = 0;
bool httpComplete = false, httpOverflow = false;
uint64_t uptimeMs() { return uint64_t(esp_timer_get_time()) / 1000; }
String preferenceString(const char* key) {
  return prefs.isKey(key) ? prefs.getString(key) : String();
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
  d["frame_bytes"] = FRAME_SIZE; d["firmware"] = "1.4.0"; d["board_model"] = BOARD_MODEL;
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
  const char* headers[] = {"Content-Type","Authorization"}; server.collectHeaders(headers,2);
  server.on("/",HTTP_GET, [] {
    if (provisioningMode) server.send_P(200,"text/html; charset=utf-8",WIFI_SETUP_UI);
    else server.send_P(200,"text/html; charset=utf-8",WEB_UI);
  });
  server.on("/setup/networks",HTTP_GET,wifiNetworks);
  server.on("/setup/connect",HTTP_POST,saveWifiConfig,readHttpBody);
  server.on("/api",HTTP_GET, [] { server.send_P(200,"text/html; charset=utf-8", API_DOCS); });
  apiRoute("/api/status",HTTP_GET,status);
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
  wifiConfigured = ssid.length() > 0;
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
  apiToken=preferenceString("api_token");
  bool tokenValid=apiToken.length()==64;
  for(size_t i=0;tokenValid && i<apiToken.length();++i)
    tokenValid=(apiToken[i]>='0'&&apiToken[i]<='9')||(apiToken[i]>='a'&&apiToken[i]<='f')||(apiToken[i]>='A'&&apiToken[i]<='F');
  if(!tokenValid){
    static const char hex[]="0123456789abcdef";apiToken="";apiToken.reserve(64);
    for(int i=0;i<32;++i){uint8_t value=uint8_t(esp_random());apiToken+=hex[value>>4];apiToken+=hex[value&15];}
    prefs.putString("api_token",apiToken);
  }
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
  Serial.printf("API bearer token (store privately): %s\n",apiToken.c_str());
  Serial.printf("Setup access point password: %s\n",apPassword.c_str());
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
  if (provisioningMode) banner["text"] = String("Wi-Fi setup\n")+apName+"\nPassword:\n"+apPassword+"\nhttp://192.168.4.1/";
  else banner["text"] = String("Connected to Wi-Fi\n")+WiFi.localIP().toString()+"\n"+BOARD_MODEL;
  banner["size"]=WIDTH<200?1:2;
#endif
  String boot;serializeJson(banner,boot);uint32_t bootJob;
  renderJson((const uint8_t*)boot.c_str(),boot.length(),bootJob);
  Serial.println("Display agent ready. Radio functions are disabled.");
}
void loop() {
  if (provisioningMode) dns.processNextRequest();
  server.handleClient();
  if (restartPending && int32_t(millis()-restartAt) >= 0) ESP.restart();
  static bool wasConnected=false;
  bool connected=WiFi.status()==WL_CONNECTED;
  if (connected && !wasConnected) {
    String ip=WiFi.localIP().toString();
    if (preferenceString("last_ip")!=ip) prefs.putString("last_ip",ip);
    Serial.printf("Wi-Fi connected: http://%s/\n",ip.c_str());
    stationLostAt=0;
    if (provisioningMode && wifiConfigured && !restartPending) {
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
