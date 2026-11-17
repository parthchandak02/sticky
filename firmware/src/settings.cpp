#include "settings.h"

#include <ArduinoJson.h>
#include <Preferences.h>

#ifndef STICKY_SERVER_URL
#define STICKY_SERVER_URL ""
#endif
#ifndef STICKY_SERVER2_URL
#define STICKY_SERVER2_URL ""
#endif
#ifndef STICKY_TOKEN
#define STICKY_TOKEN ""
#endif

Settings settings;

namespace {
constexpr const char* kNs = "sticky";
constexpr size_t kMaxWifi = 8;
}  // namespace

void Settings::load() {
  Preferences p;
  p.begin(kNs, true);
  server = p.getString("server", STICKY_SERVER_URL).c_str();
  server2 = p.getString("server2", STICKY_SERVER2_URL).c_str();
  via = p.getUChar("via", 0) ? 1 : 0;
  token = p.getString("token", STICKY_TOKEN).c_str();
  chime = p.getBool("chime", true);
  failedFw = p.getString("failed_fw", "").c_str();
  const String json = p.getString("wifi", "[]");
  p.end();

  server = cleanUrl(server);
  server2 = cleanUrl(server2);
  wifi.clear();
  JsonDocument doc;
  if (deserializeJson(doc, json) == DeserializationError::Ok) {
    for (JsonObjectConst n : doc.as<JsonArrayConst>()) {
      wifi.push_back({n["s"] | "", n["p"] | ""});
    }
  }
}

void Settings::save() const {
  JsonDocument doc;
  JsonArray arr = doc.to<JsonArray>();
  for (const auto& n : wifi) {
    JsonObject o = arr.add<JsonObject>();
    o["s"] = n.ssid;
    o["p"] = n.pass;
  }
  String json;
  serializeJson(doc, json);
  Preferences p;
  p.begin(kNs, false);
  p.putString("server", server.c_str());
  p.putString("server2", server2.c_str());
  p.putUChar("via", via);
  p.putString("token", token.c_str());
  p.putBool("chime", chime);
  p.putString("failed_fw", failedFw.c_str());
  p.putString("wifi", json);
  p.end();
}

bool Settings::addWifi(const std::string& ssid, const std::string& pass) {
  if (ssid.empty()) return false;
  removeWifi(ssid);
  if (wifi.size() >= kMaxWifi) wifi.pop_back();
  wifi.insert(wifi.begin(), {ssid, pass});
  return true;
}

bool Settings::hasWifi(const std::string& ssid) const {
  for (const auto& n : wifi)
    if (n.ssid == ssid) return true;
  return false;
}

std::string Settings::cleanUrl(const std::string& url) {
  size_t a = 0, b = url.size();
  while (a < b && isspace(static_cast<unsigned char>(url[a]))) a++;
  while (b > a && (isspace(static_cast<unsigned char>(url[b - 1])) || url[b - 1] == '/')) b--;
  std::string u = url.substr(a, b - a);
  if (u.rfind("http://", 0) != 0 && u.rfind("https://", 0) != 0) return "";
  return u;
}

bool Settings::removeWifi(const std::string& ssid) {
  for (auto it = wifi.begin(); it != wifi.end(); ++it) {
    if (it->ssid == ssid) {
      wifi.erase(it);
      return true;
    }
  }
  return false;
}
