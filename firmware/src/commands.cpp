#include "commands.h"

#include <WiFi.h>
#include <esp32-hal-log.h>

#include "net.h"
#include "settings.h"

namespace commands {
namespace {
constexpr const char* TAG = "cmd";
Hooks hooks;

void feedback(const char* text) {
  if (hooks.feedback) hooks.feedback(text);
}

void savedList(JsonDocument& doc) {
  JsonArray arr = doc["saved"].to<JsonArray>();
  for (const auto& n : settings.wifi) arr.add(n.ssid);
}

bool truthy(JsonVariantConst v) {
  if (v.is<bool>()) return v.as<bool>();
  if (v.is<int>()) return v.as<int>() != 0;
  const std::string s = v | "";
  return s == "on" || s == "true" || s == "1" || s == "yes";
}

void send(JsonDocument& doc) {
  std::string json;
  serializeJson(doc, json);
  report(json);
}

void runOne(JsonObjectConst c) {
  const std::string cmd = c["cmd"] | "";
  ESP_LOGI(TAG, "command %s", cmd.c_str());
  JsonDocument r;
  r["cmd"] = cmd;

  if (cmd == "ota") {
    feedback("Checking for an update...");
    r["result"] = hooks.ota ? hooks.ota() : "unavailable";
  } else if (cmd == "wifi_test") {
    feedback("Testing Wi-Fi...");
    WiFi.disconnect(false, false);
    const uint32_t t0 = millis();
    const bool ok = net::connect();
    r["ok"] = ok;
    r["join_ms"] = millis() - t0;
    r["ssid"] = WiFi.SSID().c_str();
    r["rssi"] = WiFi.RSSI();
    r["ip"] = WiFi.localIP().toString().c_str();
    r["bssid"] = WiFi.BSSIDstr().c_str();
    r["channel"] = WiFi.channel();
    const int lan = net::ping(settings.server);
    const int pub = net::ping(settings.server2);
    if (lan >= 0) r["lan_ms"] = lan;
    else r["lan_ms"] = nullptr;
    if (pub >= 0) r["public_ms"] = pub;
    else r["public_ms"] = nullptr;
    r["ok"] = ok && (lan >= 0 || pub >= 0);
    r["server"] = net::base();
    r["via"] = net::via();
  } else if (cmd == "wifi_scan") {
    feedback("Scanning for networks...");
    JsonArray arr = r["networks"].to<JsonArray>();
    for (const auto& n : net::scan()) {
      JsonObject o = arr.add<JsonObject>();
      o["ssid"] = n.ssid;
      o["rssi"] = n.rssi;
      o["secure"] = n.secure;
      o["saved"] = settings.hasWifi(n.ssid);
    }
  } else if (cmd == "wifi_add") {
    const std::string ssid = c["ssid"] | "";
    const bool ok = settings.addWifi(ssid, c["pass"] | "");
    if (ok) settings.save();
    r["ok"] = ok;
    savedList(r);
  } else if (cmd == "wifi_forget") {
    const bool ok = settings.removeWifi(c["ssid"] | "");
    if (ok) settings.save();
    r["ok"] = ok;
    savedList(r);
  } else if (cmd == "portal") {
    if (!hooks.portal) return;
    const portal::Outcome o = hooks.portal();  // reports nothing until it leaves
    r["ok"] = o.ok;
    r["result"] = o.result;
    if (!o.ssid.empty()) r["ssid"] = o.ssid;
    savedList(r);
  } else if (cmd == "set") {
    const std::string key = c["key"] | "";
    JsonVariantConst v = c["value"];
    bool ok = true;
    if (key == "server") {
      const std::string u = Settings::cleanUrl(v | "");
      ok = !u.empty();  // never leave the device without a home URL
      if (ok) settings.server = u;
    } else if (key == "server2") {
      const std::string raw = v | "";
      const std::string u = Settings::cleanUrl(raw);
      ok = raw.empty() || !u.empty();
      if (ok) settings.server2 = u;
    } else if (key == "chime") {
      settings.chime = truthy(v);
    } else {
      ok = false;
      r["error"] = "unknown key";
    }
    if (ok) settings.save();
    r["ok"] = ok;
    r["key"] = key;
  } else if (cmd == "reboot") {
    feedback("Restarting...");
    delay(300);
    ESP.restart();
  } else {
    r["ok"] = false;
    r["error"] = "unknown command";
  }
  send(r);
}
}  // namespace

void begin(const Hooks& h) { hooks = h; }

int run(JsonVariantConst list) {
  int n = 0;
  if (list.is<JsonObjectConst>()) {  // a single command instead of a list
    runOne(list.as<JsonObjectConst>());
    return 1;
  }
  for (JsonVariantConst c : list.as<JsonArrayConst>()) {
    if (!c.is<JsonObjectConst>()) continue;
    runOne(c.as<JsonObjectConst>());
    n++;
  }
  return n;
}

int report(const std::string& json) {
  net::Response r = net::postJson("/api/device/report", json, 10000);
  if (r.status < 200 || r.status >= 300) ESP_LOGW(TAG, "report: HTTP %d", r.status);
  net::freeBody(r);
  return r.status;
}

}  // namespace commands
