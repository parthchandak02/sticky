#include "console.h"

#include <Arduino.h>
#include <WiFi.h>

#include "net.h"
#include "settings.h"

namespace console {
namespace {
Hooks hooks;
std::string line;

void reply(const std::string& s) { Serial.printf("%s\n", s.c_str()); }

// Splits on spaces; the last argument keeps its spaces (Wi-Fi passwords may contain them).
std::vector<std::string> split(const std::string& s, size_t maxParts) {
  std::vector<std::string> out;
  size_t i = 0;
  while (i < s.size()) {
    while (i < s.size() && s[i] == ' ') i++;
    if (i >= s.size()) break;
    if (out.size() + 1 == maxParts) {
      out.push_back(s.substr(i));
      break;
    }
    size_t j = s.find(' ', i);
    if (j == std::string::npos) j = s.size();
    out.push_back(s.substr(i, j - i));
    i = j;
  }
  return out;
}

void run(const std::string& cmd) {
  auto a = split(cmd, 4);
  if (a.empty()) return;
  const std::string& c = a[0];
  if (c == "help") {
    reply("status | wakelog | wifi list | wifi add <ssid> <password> | wifi forget <ssid> | wifi scan | wifi test");
    reply("server <url> | server2 <url>|none | token <token> | chime on|off | show <frame> | ota | portal | reboot");
  } else if (c == "status") {
    reply(hooks.status ? hooks.status() : "?");
  } else if (c == "wakelog") {
    reply(hooks.wakelog ? hooks.wakelog() : "?");
  } else if (c == "wifi" && a.size() >= 2 && a[1] == "list") {
    for (const auto& n : settings.wifi) reply("  " + n.ssid);
    if (settings.wifi.empty()) reply("  (none)");
  } else if (c == "wifi" && a.size() >= 3 && a[1] == "add") {
    settings.addWifi(a[2], a.size() >= 4 ? a[3] : "");
    settings.save();
    reply("saved " + a[2]);
  } else if (c == "wifi" && a.size() >= 3 && (a[1] == "forget" || a[1] == "rm")) {
    // The name may contain spaces: take everything after the verb.
    const std::string name = split(cmd, 3).back();
    reply(settings.removeWifi(name) ? "forgot " + name : "not found");
    settings.save();
  } else if (c == "wifi" && a.size() >= 2 && a[1] == "scan") {
    reply("scanning...");
    for (const auto& n : net::scan()) {
      reply("  " + std::to_string(n.rssi) + " dBm  " + (n.secure ? "" : "(open) ") + n.ssid +
            (settings.hasWifi(n.ssid) ? "  [saved]" : ""));
    }
  } else if (c == "wifi" && a.size() >= 2 && a[1] == "test") {
    WiFi.disconnect(false, false);
    const uint32_t t0 = millis();
    const bool ok = net::connect();
    reply(ok ? "joined " + std::string(WiFi.SSID().c_str()) + " in " + std::to_string(millis() - t0) + " ms, " +
                   std::to_string(WiFi.RSSI()) + " dBm, " + WiFi.localIP().toString().c_str()
             : "could not join any saved network");
    if (ok) {
      reply("  lan    " + settings.server + ": " + std::to_string(net::ping(settings.server)) + " ms");
      if (!settings.server2.empty())
        reply("  public " + settings.server2 + ": " + std::to_string(net::ping(settings.server2)) + " ms");
    }
  } else if (c == "server" && a.size() >= 2) {
    const std::string u = Settings::cleanUrl(a[1]);
    if (u.empty()) {
      reply("need an http:// or https:// URL");
    } else {
      settings.server = u;
      settings.save();
      reply("server " + settings.server);
    }
  } else if (c == "server2" && a.size() >= 2) {
    const std::string u = a[1] == "none" ? "" : Settings::cleanUrl(a[1]);
    if (a[1] != "none" && u.empty()) {
      reply("need an https:// URL, or none");
    } else {
      settings.server2 = u;
      settings.save();
      reply("server2 " + (u.empty() ? std::string("(none)") : u));
    }
  } else if (c == "portal") {
    reply("opening the setup hotspot (any key closes it)");
    if (hooks.portal) hooks.portal();
  } else if (c == "token" && a.size() >= 2) {
    settings.token = a[1];
    settings.save();
    reply("token saved");
  } else if (c == "chime" && a.size() >= 2) {
    settings.chime = a[1] == "on";
    settings.save();
    reply(settings.chime ? "chime on" : "chime off");
  } else if (c == "show" && a.size() >= 2) {
    if (hooks.show) hooks.show(a[1]);
  } else if (c == "ota") {
    reply(hooks.ota ? hooks.ota() : "?");
  } else if (c == "reboot") {
    reply("rebooting");
    delay(100);
    ESP.restart();
  } else {
    reply("unknown command, try help");
  }
}
}  // namespace

void begin(const Hooks& h) { hooks = h; }

void poll() {
  while (Serial.available()) {
    const char ch = static_cast<char>(Serial.read());
    if (ch == '\r') continue;
    if (ch == '\n') {
      std::string cmd = line;
      line.clear();
      run(cmd);
    } else if (line.size() < 200) {
      line += ch;
    }
  }
}

}  // namespace console
