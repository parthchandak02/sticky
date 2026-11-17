// Settings kept in NVS. First boot fills them from build flags and from CrossMux's saved Wi-Fi on the SD card.
#pragma once

#include <Arduino.h>

#include <string>
#include <vector>

struct WifiNet {
  std::string ssid;
  std::string pass;
};

struct Settings {
  std::string server;   // home (LAN) URL, e.g. http://192.168.4.25:8787 (no trailing slash)
  std::string server2;  // public URL, https (verified with the certificate bundle); may be empty
  uint8_t via = 0;      // which one worked last: 0 server, 1 server2
  std::string token;
  std::vector<WifiNet> wifi;  // newest first; joined strongest first
  bool chime = true;          // the server can still turn chimes off per event
  std::string failedFw;       // a version that failed once is never installed again

  void load();
  void save() const;
  bool addWifi(const std::string& ssid, const std::string& pass);  // first in the list; replaces an existing ssid
  bool removeWifi(const std::string& ssid);
  bool hasWifi(const std::string& ssid) const;
  // A server URL as typed or sent: trims spaces and trailing slashes; "" if it is not http(s).
  static std::string cleanUrl(const std::string& url);
};

extern Settings settings;
