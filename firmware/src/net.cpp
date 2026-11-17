#include "net.h"

#include <HTTPClient.h>
#include <NetworkClientSecure.h>
#include <WiFi.h>
#include <esp32-hal-log.h>
#include <esp_attr.h>

#include <algorithm>
#include <memory>

#include "hw.h"
#include "settings.h"
#include "wakelog.h"

Telemetry telemetry;

// The ESP-IDF root certificate bundle, linked into the framework's mbedtls library.
extern const uint8_t kCrtBundleStart[] asm("_binary_x509_crt_bundle_start");
extern const uint8_t kCrtBundleEnd[] asm("_binary_x509_crt_bundle_end");

namespace net {
namespace {
constexpr const char* TAG = "net";

// Kept across deep sleep: which server answered last, and the access point we joined, so a timer
// wake can rejoin without a scan.
RTC_DATA_ATTR uint8_t rtcVia = 0xFF;  // 0xFF: not known yet, read NVS
RTC_DATA_ATTR char rtcSsid[33] = "";
RTC_DATA_ATTR uint8_t rtcBssid[6] = {0};
RTC_DATA_ATTR uint8_t rtcChannel = 0;

bool sawSaved = true;

const std::string& url(int i) { return i == 0 ? settings.server : settings.server2; }

int active() {
  if (rtcVia > 1) rtcVia = settings.via;
  if (url(rtcVia).empty() && !url(1 - rtcVia).empty()) return 1 - rtcVia;
  return rtcVia;
}

void setActive(int i) {
  rtcVia = static_cast<uint8_t>(i);
  if (settings.via != i) {
    settings.via = static_cast<uint8_t>(i);
    settings.save();
  }
  ESP_LOGI(TAG, "using the %s server", i == 0 ? "LAN" : "public");
}

bool isHttps(const std::string& u) { return u.rfind("https://", 0) == 0; }

// Transport failures and gateway errors (the tunnel up but the server behind it down) are worth trying
// the other URL for; anything the server itself answered is not.
bool unreachable(int status) {
  return status < 0 || status == 502 || status == 503 || status == 504 || (status >= 520 && status <= 530);
}

std::unique_ptr<NetworkClient> makeClient(const std::string& u) {
  if (!isHttps(u)) return std::unique_ptr<NetworkClient>(new NetworkClient());
  auto* c = new NetworkClientSecure();
  c->setCACertBundle(kCrtBundleStart, static_cast<size_t>(kCrtBundleEnd - kCrtBundleStart));
  c->setHandshakeTimeout(12);
  return std::unique_ptr<NetworkClient>(c);
}

void addHeaders(HTTPClient& http) {
  http.addHeader("X-Sticky-Token", settings.token.c_str());
  http.addHeader("X-Sticky-Fw", STICKY_FW_VERSION);
  if (telemetry.battery >= 0) http.addHeader("X-Sticky-Battery", String(telemetry.battery));
  http.addHeader("X-Sticky-Charging", telemetry.charging ? "1" : "0");
  if (!isnan(telemetry.tempC)) http.addHeader("X-Sticky-Temp", String(telemetry.tempC, 1));
  if (!isnan(telemetry.humidity)) http.addHeader("X-Sticky-Humidity", String(telemetry.humidity, 0));
  http.addHeader("X-Sticky-Rssi", String(WiFi.RSSI()));
  http.addHeader("X-Sticky-Orient", telemetry.orient);
  http.addHeader("X-Sticky-Ssid", urlEncode(WiFi.SSID().c_str()).c_str());
  http.addHeader("X-Sticky-Ip", WiFi.localIP().toString());
  std::string saved;
  for (const auto& n : settings.wifi) {
    if (!saved.empty()) saved += ',';
    saved += urlEncode(n.ssid);
  }
  http.addHeader("X-Sticky-Wifi-Saved", saved.c_str());
  if (!telemetry.otaResult.empty()) {
    http.addHeader("X-Sticky-Ota", urlEncode(telemetry.otaResult).c_str());
    http.addHeader("X-Sticky-Ota-Age", String((wakelog::now() - telemetry.otaAt) / 60));
  }
  http.addHeader("X-Sticky-Wake", telemetry.wake);
  http.addHeader("X-Sticky-Usb", telemetry.usb ? "1" : "0");
  http.addHeader("X-Sticky-Via", via());
  http.addHeader("X-Sticky-Uptime", String(wakelog::now()));
}

Response finish(HTTPClient& http, int code) {
  Response r;
  r.status = code;
  r.etag = http.header("ETag").c_str();
  if (code <= 0 || code == 304) return r;
  NetworkClient* stream = http.getStreamPtr();
  if (!stream) {
    r.status = -6;
    return r;
  }
  const int total = http.getSize();  // -1 when chunked or unknown
  size_t cap = total > 0 ? static_cast<size_t>(total) : 64 * 1024;
  r.body = static_cast<uint8_t*>(ps_malloc(cap + 1));
  if (!r.body) {
    r.status = -100;
    return r;
  }
  const uint32_t deadline = millis() + 25000;
  while ((total < 0 || r.len < static_cast<size_t>(total)) && millis() < deadline) {
    const size_t avail = stream->available();
    if (!avail) {
      // Decrypted TLS data can still be buffered after the peer closed: only stop when nothing is left.
      if (!http.connected()) break;
      delay(2);
      continue;
    }
    if (r.len + avail > cap) {
      if (total > 0) break;
      cap *= 2;
      auto* grown = static_cast<uint8_t*>(ps_realloc(r.body, cap + 1));
      if (!grown) {
        r.status = -101;
        return r;
      }
      r.body = grown;
    }
    const int n = stream->readBytes(r.body + r.len, std::min<size_t>(avail, cap - r.len));
    if (n > 0) r.len += static_cast<size_t>(n);
    hw::feed();
  }
  r.body[r.len] = 0;  // handy for JSON
  if (total > 0 && r.len != static_cast<size_t>(total)) r.status = -102;  // short read
  return r;
}

struct Request {
  const char* method;
  std::string path;
  std::string etag;
  const uint8_t* body = nullptr;
  size_t len = 0;
  const char* contentType = nullptr;
  uint32_t timeoutMs = 15000;
};

void prepare(HTTPClient& http, const std::string& base, uint32_t timeoutMs) {
  http.setTimeout(timeoutMs);
  http.setConnectTimeout(isHttps(base) ? 8000 : 3000);  // a LAN address away from home fails fast
  http.setReuse(false);
  const char* keep[] = {"ETag"};
  http.collectHeaders(keep, 1);
}

Response once(const std::string& base, const Request& q) {
  auto client = makeClient(base);
  HTTPClient http;
  prepare(http, base, q.timeoutMs);
  if (!http.begin(*client, (base + q.path).c_str())) return {-1};
  addHeaders(http);
  if (!q.etag.empty()) http.addHeader("If-None-Match", q.etag.c_str());
  if (q.contentType) http.addHeader("Content-Type", q.contentType);
  int code;
  if (strcmp(q.method, "GET") == 0) code = http.GET();
  else code = http.POST(const_cast<uint8_t*>(q.body), q.len);
  Response r = finish(http, code);
  http.end();
  return r;
}

Response request(const Request& q) {
  if (!connected() && !connect()) return {-1};
  const int first = active();
  Response r{-1};
  for (int k = 0; k < 2; k++) {
    const int i = k == 0 ? first : 1 - first;
    if (url(i).empty()) continue;
    hw::feed();
    freeBody(r);
    r = once(url(i), q);
    if (!unreachable(r.status)) {
      if (i != rtcVia) setActive(i);
      return r;
    }
    ESP_LOGW(TAG, "%s %s via %s: %d", q.method, q.path.c_str(), i == 0 ? "LAN" : "public", r.status);
  }
  return r;
}
}  // namespace

bool connect(uint32_t timeoutMs) {
  if (WiFi.status() == WL_CONNECTED) return true;
  sawSaved = true;
  if (settings.wifi.empty()) {
    ESP_LOGW(TAG, "no saved Wi-Fi");
    sawSaved = false;
    return false;
  }
  WiFi.persistent(false);  // our own list lives in NVS; don't rewrite the driver's copy on every wake
  if (WiFi.getMode() != WIFI_AP_STA) WiFi.mode(WIFI_STA);
  WiFi.setSleep(true);
  const uint32_t deadline = millis() + timeoutMs;

  // Fast path: rejoin the access point from last time without scanning.
  if (rtcChannel && *rtcSsid) {
    for (const auto& n : settings.wifi) {
      if (n.ssid != rtcSsid) continue;
      WiFi.begin(n.ssid.c_str(), n.pass.c_str(), rtcChannel, rtcBssid, true);
      const uint32_t until = millis() + 5000;
      while (WiFi.status() != WL_CONNECTED && millis() < until) {
        delay(50);
        hw::feed();
      }
      if (WiFi.status() == WL_CONNECTED) {
        ESP_LOGI(TAG, "rejoined %s, %s, %d dBm", n.ssid.c_str(), WiFi.localIP().toString().c_str(), WiFi.RSSI());
        return true;
      }
      WiFi.disconnect(false, false);
      rtcChannel = 0;
      break;
    }
  }

  const int found = WiFi.scanNetworks(false, false, false, 120);
  // Strongest known network first (the scan is sorted by signal); then each saved one blind (hidden SSIDs).
  std::vector<const WifiNet*> order;
  for (int i = 0; i < found; i++) {
    for (const auto& n : settings.wifi) {
      if (WiFi.SSID(i) == n.ssid.c_str() && std::find(order.begin(), order.end(), &n) == order.end())
        order.push_back(&n);
    }
  }
  sawSaved = !order.empty() || found < 0;  // a failed scan proves nothing
  for (const auto& n : settings.wifi) {
    if (std::find(order.begin(), order.end(), &n) == order.end()) order.push_back(&n);
  }
  WiFi.scanDelete();
  for (auto* n : order) {
    ESP_LOGI(TAG, "joining %s", n->ssid.c_str());
    WiFi.begin(n->ssid.c_str(), n->pass.c_str());
    const uint32_t netDeadline = std::min(deadline, static_cast<uint32_t>(millis() + 8000));
    while (WiFi.status() != WL_CONNECTED && millis() < netDeadline) {
      delay(50);
      hw::feed();
    }
    if (WiFi.status() == WL_CONNECTED) {
      ESP_LOGI(TAG, "connected to %s, %s, %d dBm", n->ssid.c_str(), WiFi.localIP().toString().c_str(), WiFi.RSSI());
      strlcpy(rtcSsid, n->ssid.c_str(), sizeof(rtcSsid));
      memcpy(rtcBssid, WiFi.BSSID(), 6);
      rtcChannel = static_cast<uint8_t>(WiFi.channel());
      return true;
    }
    WiFi.disconnect(false, false);
    if (millis() >= deadline) break;
  }
  ESP_LOGW(TAG, "no network joined%s", sawSaved ? "" : " (none of the saved ones in range)");
  return false;
}

bool connected() { return WiFi.status() == WL_CONNECTED; }

bool sawSavedNetwork() { return sawSaved; }

void off() {
  WiFi.disconnect(true, false);
  WiFi.mode(WIFI_OFF);
}

int rssi() { return connected() ? WiFi.RSSI() : 0; }

std::vector<ScanResult> scan() {
  if (WiFi.getMode() == WIFI_OFF) WiFi.mode(WIFI_STA);
  const int found = WiFi.scanNetworks(false, false, false, 150);
  std::vector<ScanResult> out;
  for (int i = 0; i < found; i++) {
    const std::string ssid = WiFi.SSID(i).c_str();
    if (ssid.empty()) continue;
    bool dup = false;
    for (auto& o : out) {
      if (o.ssid == ssid) {
        o.rssi = std::max(o.rssi, static_cast<int>(WiFi.RSSI(i)));
        dup = true;
      }
    }
    if (!dup) out.push_back({ssid, WiFi.RSSI(i), WiFi.encryptionType(i) != WIFI_AUTH_OPEN});
  }
  WiFi.scanDelete();
  std::sort(out.begin(), out.end(), [](const ScanResult& a, const ScanResult& b) { return a.rssi > b.rssi; });
  if (out.size() > 24) out.resize(24);
  return out;
}

const std::string& base() { return url(active()); }

const char* via() { return active() == 0 ? "lan" : "public"; }

void freeBody(Response& r) {
  free(r.body);
  r.body = nullptr;
  r.len = 0;
}

Response get(const std::string& path, const std::string& etag, uint32_t timeoutMs) {
  Request q{"GET", path, etag};
  q.timeoutMs = timeoutMs;
  return request(q);
}

Response postJson(const std::string& path, const std::string& json, uint32_t timeoutMs) {
  Request q{"POST", path, ""};
  q.body = reinterpret_cast<const uint8_t*>(json.data());
  q.len = json.size();
  q.contentType = "application/json";
  q.timeoutMs = timeoutMs;
  return request(q);
}

Response postBytes(const std::string& path, const uint8_t* data, size_t len, const char* contentType,
                   uint32_t timeoutMs) {
  Request q{"POST", path, ""};
  q.body = data;
  q.len = len;
  q.contentType = contentType;
  q.timeoutMs = timeoutMs;
  return request(q);
}

int getStream(const std::string& path, uint32_t timeoutMs,
              const std::function<bool(const uint8_t* data, size_t len)>& sink) {
  if (!connected() && !connect()) return -1;
  const int first = active();
  int status = -1;
  for (int k = 0; k < 2; k++) {
    const int i = k == 0 ? first : 1 - first;
    if (url(i).empty()) continue;
    auto client = makeClient(url(i));
    HTTPClient http;
    prepare(http, url(i), timeoutMs);
    if (!http.begin(*client, (url(i) + path).c_str())) continue;
    addHeaders(http);
    status = http.GET();
    if (unreachable(status)) {
      http.end();
      continue;
    }
    if (i != rtcVia) setActive(i);
    if (status != 200) {
      http.end();
      return status;
    }
    NetworkClient* s = http.getStreamPtr();
    const int total = http.getSize();
    static uint8_t buf[4096];
    size_t got = 0;
    uint32_t lastData = millis();
    bool stopped = false;
    while ((total < 0 || got < static_cast<size_t>(total)) && millis() - lastData < timeoutMs) {
      const size_t avail = s ? s->available() : 0;
      if (!avail) {
        if (!http.connected()) break;
        delay(2);
        continue;
      }
      const int n = s->readBytes(buf, std::min(avail, sizeof(buf)));
      if (n <= 0) continue;
      lastData = millis();
      got += static_cast<size_t>(n);
      hw::feed();
      if (!sink(buf, static_cast<size_t>(n))) {
        stopped = true;
        break;
      }
    }
    http.end();
    if (stopped) return -103;
    if (total > 0 && got != static_cast<size_t>(total)) return -102;
    return 200;
  }
  return status;
}

int ping(const std::string& u, uint32_t timeoutMs) {
  if (u.empty() || (!connected() && !connect())) return -1;
  hw::feed();
  auto client = makeClient(u);
  HTTPClient http;
  prepare(http, u, timeoutMs);
  const uint32_t t0 = millis();
  if (!http.begin(*client, (u + "/healthz").c_str())) return -1;
  addHeaders(http);
  const int code = http.GET();
  if (code == 200) http.getString();
  http.end();
  return code == 200 ? static_cast<int>(millis() - t0) : -1;
}

std::string urlEncode(const std::string& s) {
  static const char* hex = "0123456789ABCDEF";
  std::string out;
  out.reserve(s.size());
  for (const unsigned char c : s) {
    if (isalnum(c) || c == '-' || c == '_' || c == '.' || c == '~') {
      out += static_cast<char>(c);
    } else {
      out += '%';
      out += hex[c >> 4];
      out += hex[c & 15];
    }
  }
  return out;
}

}  // namespace net
