// Setup hotspot: the device opens its own Wi-Fi network (Sticky-XXXX, random 8-digit password), shows
// two QR codes on the panel (join it, open the page) and serves a small page at http://192.168.4.1/ to
// pick a network and type its password. Captive DNS makes phones open the page by themselves.
#pragma once

#include <functional>
#include <string>

namespace portal {

struct Outcome {
  bool ok = false;     // a network was saved and joined
  std::string result;  // "joined", "timeout", "key", "failed"
  std::string ssid;    // the network saved (if any)
};

// Blocks until a network is saved and joined, 10 minutes pass without use, or anyKey() is true.
// Leaves Wi-Fi in station mode (connected when ok), the panel showing the portal screen.
Outcome run(const std::function<bool()>& anyKey);

}  // namespace portal
