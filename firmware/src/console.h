// Serial console (115200): setup and diagnostics over USB.
//   status | wakelog | wifi list | wifi add <ssid> <password> | wifi forget <ssid> | wifi scan | wifi test
//   server <url> | server2 <url>|none | token <token> | chime on|off | show <frame> | ota | portal | reboot
#pragma once

#include <functional>
#include <string>

namespace console {

struct Hooks {
  std::function<std::string()> status;
  std::function<void(const std::string& frame)> show;
  std::function<std::string()> ota;
  std::function<void()> portal;
  std::function<std::string()> wakelog;
};

void begin(const Hooks& hooks);
void poll();  // call from loop()

}  // namespace console
