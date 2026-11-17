// Wi-Fi and HTTP(S) to sticky-server. Every request carries the token, the firmware version and telemetry.
//
// Two server URLs: settings.server (home LAN, http) and settings.server2 (public, https, checked against
// the ESP-IDF certificate bundle). Each request goes to the one that worked last, and falls back to the
// other when it cannot be reached; the winner is remembered (RTC and NVS).
#pragma once

#include <Arduino.h>

#include <functional>
#include <string>
#include <vector>

struct Telemetry {
  int battery = -1;  // percent, -1 unknown
  bool charging = false;
  bool usb = false;  // best guess at external power
  float tempC = NAN;
  float humidity = NAN;
  const char* orient = "landscape";
  const char* wake = "power";  // timer, key, touch, power
  std::string otaResult;       // last update check, e.g. "up to date"
  uint32_t otaAt = 0;          // wakelog::now() of that check, 0 never
};

extern Telemetry telemetry;

namespace net {

// Connect to the strongest saved network. Returns true when connected (waits up to timeoutMs).
bool connect(uint32_t timeoutMs = 15000);
bool connected();
void off();
int rssi();
// After connect() failed: did the scan see any saved network at all? (false: none in range)
bool sawSavedNetwork();

struct ScanResult {
  std::string ssid;
  int rssi;
  bool secure;
};
// Scan (blocking, about 2-3 s). One entry per SSID, strongest first, hidden networks left out.
std::vector<ScanResult> scan();

// The server URL in use and its name for the X-Sticky-Via header.
const std::string& base();
const char* via();  // "lan" or "public"

struct Response {
  int status = 0;           // HTTP status, or <0 for a transport error
  uint8_t* body = nullptr;  // PSRAM, owned by the caller (free with net::freeBody)
  size_t len = 0;
  std::string etag;
};
void freeBody(Response& r);

// GET path (relative to the server). etag: send If-None-Match; a 304 has status 304 and no body.
Response get(const std::string& path, const std::string& etag = "", uint32_t timeoutMs = 15000);
// POST a JSON body; the response body is returned like get().
Response postJson(const std::string& path, const std::string& json, uint32_t timeoutMs = 15000);
// POST raw bytes (voice upload).
Response postBytes(const std::string& path, const uint8_t* data, size_t len, const char* contentType,
                   uint32_t timeoutMs = 60000);
// GET path and hand the body to sink in chunks (firmware download). sink returns false to stop.
// Returns the HTTP status (200 when the whole body was streamed), or <0.
int getStream(const std::string& path, uint32_t timeoutMs,
              const std::function<bool(const uint8_t* data, size_t len)>& sink);
// GET <url>/healthz on one server URL directly (no fallback). Returns milliseconds, or -1.
int ping(const std::string& url, uint32_t timeoutMs = 8000);

// Percent-encode for a header value or query.
std::string urlEncode(const std::string& s);

}  // namespace net
