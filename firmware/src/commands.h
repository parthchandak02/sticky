// Commands from the server (docs/design/settings.md, "Commands"): delivered in the "do" list of an
// /api/action response or of /screen/deck. Each one runs, then its result is posted to
// /api/device/report as {"cmd": ..., fields}.
#pragma once

#include <ArduinoJson.h>

#include <functional>
#include <string>

#include "portal.h"

namespace commands {

struct Hooks {
  std::function<std::string()> ota;           // check for an update now; returns the result line
  std::function<portal::Outcome()> portal;    // run the setup hotspot
  std::function<void(const char*)> feedback;  // a quick local note on the panel while a slow command runs
};

void begin(const Hooks& hooks);

// Runs every command in the list in order. Returns how many ran.
int run(JsonVariantConst list);

// Post one report ({"cmd": ...}). Returns the HTTP status (<0: not reached).
int report(const std::string& json);

}  // namespace commands
