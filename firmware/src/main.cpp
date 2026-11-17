// Sticky firmware: shows sticky-server's screens and sends back what you do with them.
//
// Cycle: wake -> join Wi-Fi -> ask the server for the deck -> fetch the current frame (ETag, so an
// unchanged screen costs one small request and no refresh) -> run any queued commands -> handle touch,
// keys and voice -> on battery, sleep until a key or the server's wake time; on USB power, stay awake
// and poll.

#include <Arduino.h>
#include <ArduinoJson.h>
#include <BoardConfig.h>
#include <InputManager.h>
#include <WiFi.h>
#include <esp32-hal-log.h>
#include <esp_ota_ops.h>
#include <esp_system.h>

#include "commands.h"
#include "console.h"
#include "display.h"
#include "frame.h"
#include "gesture.h"
#include "hw.h"
#include "net.h"
#include "ota.h"
#include "portal.h"
#include "settings.h"
#include "voice.h"
#include "wakelog.h"

// TLS handshakes need more stack than Arduino's default 8 KB loop task.
SET_LOOP_TASK_STACK_SIZE(16 * 1024);

namespace {
constexpr const char* TAG = "main";
constexpr uint32_t kAwakeOnBatteryMs = 60000;   // stay up a minute after the last touch on battery
constexpr uint32_t kPollOnUsbMs = 5000;         // on USB power, check for prompts and commands this often
constexpr uint32_t kPollOnBatteryMs = 30000;
constexpr uint32_t kRedrawEveryMs = 5UL * 60 * 1000;  // and redraw the page at most this often (the clock ticks)
constexpr uint32_t kOtaEveryS = 6UL * 3600;
constexpr uint32_t kSettingsHoldMs = 1000;      // hold Down this long for Settings
constexpr uint32_t kGestureStuckMs = 20000;     // a "touch" longer than this is a stuck controller
constexpr uint32_t kRetryFirstS = 60;           // a wake that missed the server retries after 1, 2, 4... min
constexpr int kRingRadius = 40;

// Kept across deep sleep, so a timer wake can skip straight to "has anything changed?".
RTC_DATA_ATTR char rtcFrame[24] = "board";
RTC_DATA_ATTR char rtcEtag[40] = "";
RTC_DATA_ATTR uint16_t rtcPartials = 0;
RTC_DATA_ATTR uint32_t rtcWakes = 0;
RTC_DATA_ATTR uint32_t rtcSleepS = 1800;  // the server's last sleep_seconds
RTC_DATA_ATTR uint32_t rtcOtaAt = 0;      // wakelog::now() of the last update check (0: never)
RTC_DATA_ATTR char rtcOtaResult[48] = "";

InputManager input;
GestureReader gestures;
Frame current;

struct Deck {
  std::vector<std::string> pages{"board"};
  std::string start = "board";
  uint32_t sleepSeconds = 1800;
  bool chime = false;
  uint32_t holdMs = 1000;
  uint16_t fullEvery = 8;
  std::string manifest = "/firmware/sticky-os.json";
} deck;

bool serverOk = false;
bool lastChime = false;
bool glassDirty = false;  // the panel shows something of ours (message, portal): next frame gets a full refresh
uint32_t lastActivity = 0, lastPoll = 0, lastDraw = 0;
uint32_t downSince = 0;
bool downHeld = false, downFired = false;
const Hotspot* holdTarget = nullptr;

void message(const char* title, const char* detail) {
  display::message(title, detail);
  glassDirty = true;
}

// Learn the server URLs from the deck: ["http://lan:8787", "https://public"]. Only valid URLs are taken,
// so a bad or empty entry never leaves the device without a way home.
void learnServers(JsonArrayConst servers) {
  bool changed = false;
  if (servers.size() >= 1) {
    const std::string lan = Settings::cleanUrl(servers[0] | "");
    if (!lan.empty() && lan != settings.server) {
      settings.server = lan;
      changed = true;
    }
  }
  if (servers.size() >= 2) {
    const std::string pub = Settings::cleanUrl(servers[1] | "");
    if (!pub.empty() && pub != settings.server2) {
      settings.server2 = pub;
      changed = true;
    }
  }
  if (changed) {
    settings.save();
    ESP_LOGI(TAG, "server URLs updated from the deck");
  }
}

// Returns the deck's "do" list (may be null) in cmds.
bool fetchDeck(JsonDocument& cmds) {
  net::Response r = net::get("/screen/deck", "", 8000);
  if (r.status != 200 || !r.body) {
    net::freeBody(r);
    return false;
  }
  JsonDocument doc;
  const bool ok = !deserializeJson(doc, reinterpret_cast<const char*>(r.body));
  net::freeBody(r);
  if (!ok) return false;
  deck.pages.clear();
  for (JsonVariantConst p : doc["deck"].as<JsonArrayConst>()) deck.pages.push_back(p.as<const char*>());
  if (deck.pages.empty()) deck.pages.push_back("board");
  deck.start = doc["start"] | deck.pages[0].c_str();
  deck.sleepSeconds = doc["sleep_seconds"] | 1800;
  if (deck.sleepSeconds < hw::kMinSleepS) deck.sleepSeconds = hw::kMinSleepS;
  if (deck.sleepSeconds > hw::kMaxSleepS) deck.sleepSeconds = hw::kMaxSleepS;
  rtcSleepS = deck.sleepSeconds;
  deck.chime = doc["chime"] | false;
  deck.holdMs = doc["hold_ms"] | 1000;
  deck.fullEvery = doc["full_refresh_every"] | 8;
  deck.manifest = doc["firmware_manifest"] | "/firmware/sticky-os.json";
  gestures.holdMs = deck.holdMs;
  if (doc["servers"].is<JsonArrayConst>()) learnServers(doc["servers"].as<JsonArrayConst>());
  if (!doc["do"].isNull()) cmds.set(doc["do"]);
  return true;
}

// Fetch a frame and show it. refresh: "full", "partial", or "auto" (full every N partials).
// Returns false when the server could not be reached.
bool show(const std::string& name, const char* refresh = "auto", bool force = false) {
  const bool same = name == current.name;
  net::Response img = net::get("/screen/" + name + ".bmp?bits=2", (same && !force && !glassDirty) ? current.etag : "", 15000);
  if (img.status == 304) {
    net::freeBody(img);
    return true;  // nothing changed on the server: no refresh at all
  }
  if (img.status != 200 || !img.body) {
    ESP_LOGW(TAG, "frame %s: HTTP %d", name.c_str(), img.status);
    net::freeBody(img);
    return false;
  }
  Frame next;
  const bool decoded = decodeBmp2(img.body, img.len, next);
  next.etag = img.etag;
  net::freeBody(img);
  if (!decoded) return false;
  next.name = name;
  net::Response hs = net::get("/screen/" + name + ".json", "", 10000);
  if (hs.status == 200 && hs.body) parseHotspots(reinterpret_cast<const char*>(hs.body), next);
  net::freeBody(hs);

  bool full = strcmp(refresh, "full") == 0 || rtcPartials >= deck.fullEvery || next.w != current.w;
  if (strcmp(refresh, "partial") == 0 && rtcPartials < deck.fullEvery * 2) full = false;
  if (glassDirty) full = true;
  display::showFrame(next, full);
  glassDirty = false;
  rtcPartials = full ? 0 : rtcPartials + 1;

  std::swap(current.pix, next.pix);
  current.w = next.w;
  current.h = next.h;
  current.name = name;
  current.etag = next.etag;
  current.hotspots = next.hotspots;
  strlcpy(rtcFrame, name.c_str(), sizeof(rtcFrame));
  strlcpy(rtcEtag, current.etag.c_str(), sizeof(rtcEtag));
  ota::markGood();  // drew a server frame: this build works
  lastDraw = millis();
  return true;
}

std::string checkOta(bool force) {
  if (!force && rtcOtaAt != 0 && wakelog::now() - rtcOtaAt < kOtaEveryS) return rtcOtaResult;
  const std::string r = ota::checkAndInstall(deck.manifest, [](const std::string& version) {
    JsonDocument rep;
    rep["cmd"] = "ota";
    rep["result"] = "installing " + version;
    std::string json;
    serializeJson(rep, json);
    commands::report(json);
    message("Updating", "Installed a new version. Restarting...");
  });
  rtcOtaAt = wakelog::now();
  if (rtcOtaAt == 0) rtcOtaAt = 1;
  strlcpy(rtcOtaResult, r.c_str(), sizeof(rtcOtaResult));
  telemetry.otaResult = r;
  telemetry.otaAt = rtcOtaAt;
  ESP_LOGI(TAG, "ota: %s", r.c_str());
  return r;
}

void sendWakelogIfDue() {
  if (!wakelog::reportDue()) return;
  const int status = commands::report(wakelog::json());
  // Any answer from the server counts (a server without the endpoint would otherwise get it every wake).
  if (status > 0) wakelog::markSent();
}

// How long to sleep now: the server's interval, or a short retry when this wake missed the server.
uint32_t sleepSeconds() {
  const uint32_t normal = serverOk ? deck.sleepSeconds : rtcSleepS;
  if (serverOk) return normal;
  const uint8_t attempt = wakelog::failStreak();  // earlier misses in a row; this one is attempt + 1
  const uint32_t retry = kRetryFirstS << (attempt < 6 ? attempt : 6);
  return retry < normal ? retry : normal;
}

[[noreturn]] void sleepNow() {
  display::sleep();
  hw::sleepFor(sleepSeconds());
}

bool anyKeyAfter(uint32_t since) {
  input.update();
  console::poll();
  return millis() - since > 1500 && input.wasAnyPressed();
}

portal::Outcome runPortal() {
  const uint32_t t0 = millis();
  wakelog::result(wakelog::Result::Portal);
  glassDirty = true;
  const portal::Outcome o = portal::run([t0] { return anyKeyAfter(t0); });
  lastActivity = millis();
  return o;
}

void runCommands(JsonVariantConst list);

// Talk to the server: deck, commands, then the right frame. Shows a status message when it can't.
bool sync(bool firstDraw, bool redraw = true) {
  if (!net::connect()) {
    serverOk = false;
    wakelog::result(wakelog::Result::NoWifi);
    if (firstDraw) message("Can't join Wi-Fi", settings.wifi.empty()
        ? "No network saved. Hold Down for Settings, or connect USB and type: wifi add <name> <password>"
        : "Saved networks are out of range or the password changed.");
    return false;
  }
  JsonDocument cmds;
  serverOk = fetchDeck(cmds);
  if (!serverOk) {
    wakelog::result(wakelog::Result::NoServer);
    if (firstDraw) message("Can't reach the Sticky server", net::base().c_str());
    return false;
  }
  wakelog::result(wakelog::Result::Ok);
  sendWakelogIfDue();
  const bool startChanged = deck.start == "approve" && current.name != "approve";
  if (deck.chime && !lastChime) hw::chime();  // a new Claude prompt is waiting
  lastChime = deck.chime;
  bool force = firstDraw;
  if (!cmds.isNull()) {
    runCommands(cmds.as<JsonVariantConst>());
    force = true;  // show the result
  }
  if (!redraw && !startChanged && !force) return true;  // nothing urgent: keep the glass as it is
  const std::string target = startChanged ? "approve" : (current.name.empty() ? deck.start : current.name);
  if (!show(target, firstDraw ? "full" : "auto", force)) serverOk = false;
  lastDraw = millis();
  return serverOk;
}

void runCommands(JsonVariantConst list) {
  commands::run(list);
  lastActivity = millis();
}

void postAction(const std::string& action) {
  JsonDocument body;
  body["frame"] = current.name;
  body["action"] = action;
  std::string json;
  serializeJson(body, json);
  net::Response r = net::postJson("/api/action", json, 15000);
  std::string next = current.name, refresh = "partial";
  bool ran = false;
  if (r.status == 200 && r.body) {
    JsonDocument doc;
    if (!deserializeJson(doc, reinterpret_cast<const char*>(r.body))) {
      next = doc["next"] | current.name.c_str();
      refresh = doc["refresh"] | "partial";
      if (!doc["do"].isNull()) {
        net::freeBody(r);
        runCommands(doc["do"].as<JsonVariantConst>());
        ran = true;
      }
    }
  } else {
    ESP_LOGW(TAG, "action %s: HTTP %d", action.c_str(), r.status);
  }
  net::freeBody(r);
  show(next, ran ? "full" : refresh.c_str(), true);
}

int deckIndex() {
  for (size_t i = 0; i < deck.pages.size(); i++)
    if (deck.pages[i] == current.name) return static_cast<int>(i);
  return -1;
}

void page(int step) {
  int i = deckIndex();
  const int n = static_cast<int>(deck.pages.size());
  i = (i < 0) ? 0 : ((i + step) % n + n) % n;
  show(deck.pages[i], "full");
}

bool onReader() { return current.name == "reader"; }

// Touch arrives in panel pixels (800x480 landscape); portrait frames are turned a quarter left.
void toFrame(int px, int py, int& fx, int& fy) {
  if (current.w == 800) {
    fx = px;
    fy = py;
  } else {
    fx = 479 - py;
    fy = px;
  }
}

void handleGesture(const Gesture& g) {
  switch (g.type) {
    case GestureType::Down: {
      holdTarget = current.hit(g.x, g.y, true);
      if (holdTarget && !holdTarget->hold) holdTarget = nullptr;
      gestures.armHold(holdTarget != nullptr);
      break;
    }
    case GestureType::HoldProgress:
      if (holdTarget) display::ring(current, g.x, g.y, kRingRadius, g.progress);
      break;
    case GestureType::HoldDone:
      if (holdTarget) {
        display::ring(current, g.x, g.y, kRingRadius, 1.0f);
        postAction(holdTarget->action);
        holdTarget = nullptr;
      }
      break;
    case GestureType::HoldCancel:
      display::restore(current, g.x - kRingRadius - 10, g.y - kRingRadius - 10, 2 * kRingRadius + 20,
                       2 * kRingRadius + 20);
      holdTarget = nullptr;
      break;
    case GestureType::Tap: {
      const Hotspot* h = current.hit(g.x, g.y, false);
      if (h && !h->hold) {  // a tap never triggers a hold-only control (allow needs the hold)
        display::tapMark(current, g.x, g.y);
        postAction(h->action);
      }
      break;
    }
    case GestureType::SwipeLeft: page(+1); break;
    case GestureType::SwipeRight: page(-1); break;
    case GestureType::SwipeUp:
    case GestureType::SwipeDown:
      if (onReader()) postAction(g.type == GestureType::SwipeUp ? "page:next" : "page:prev");
      else if (current.name == "photo" || current.name == "onthisday") postAction("photo:next");
      break;
    default: break;
  }
}

void recordVoice() {
  show("listening", "full", true);
  const std::string id = voice::recordAndUpload([] { return input.isPowerButtonPhysicallyPressed(); });
  if (id.empty()) {
    show(deck.pages[0], "full", true);
    return;
  }
  voice::waitDone(id);
  show("voice_result", "full", true);
}

std::string status() {
  char buf[640];
  snprintf(buf, sizeof(buf),
           "fw %s (%s%s)\npanel %s\nserver %s\nserver2 %s\nusing %s (%s)\nwifi %s %s, %d dBm, %s, %u saved\n"
           "frame %s, %u partials\nbattery %d%%%s%s, %.1f C, %.0f%%, %s\nwake %s, %u wakes, up %us\nota %s\n"
           "free heap %u, psram %u",
           STICKY_FW_VERSION, esp_ota_get_running_partition()->label, ota::onTrial() ? ", on trial" : "",
           display::controller(), settings.server.c_str(), settings.server2.empty() ? "(none)" : settings.server2.c_str(),
           net::via(), serverOk ? "ok" : "unreachable", net::connected() ? "connected" : "off",
           net::connected() ? WiFi.SSID().c_str() : "", net::rssi(),
           net::connected() ? WiFi.localIP().toString().c_str() : "-", static_cast<unsigned>(settings.wifi.size()),
           current.name.c_str(), rtcPartials, telemetry.battery, telemetry.charging ? " charging" : "",
           telemetry.usb ? " usb" : "", telemetry.tempC, telemetry.humidity, telemetry.orient, telemetry.wake,
           static_cast<unsigned>(rtcWakes), static_cast<unsigned>(wakelog::now()),
           rtcOtaResult[0] ? rtcOtaResult : "(not checked)", static_cast<unsigned>(ESP.getFreeHeap()),
           static_cast<unsigned>(ESP.getFreePsram()));
  return std::string(buf) + "\n" + wakelog::text();
}

void handleKeys(uint32_t now) {
  // Up: previous page (on the reader: previous page of the book).
  if (input.wasPressed(InputManager::BTN_UP)) {
    lastActivity = now;
    if (onReader()) postAction("page:prev");
    else page(-1);
  }
  // Down: next page on release; held for a second, Settings.
  if (input.wasPressed(InputManager::BTN_DOWN)) {
    downSince = now;
    downHeld = true;
    downFired = false;
  }
  if (downHeld && !downFired && input.isPressed(InputManager::BTN_DOWN) && now - downSince >= kSettingsHoldMs) {
    downFired = true;
    lastActivity = now;
    show("settings", "full", true);
  }
  if (downHeld && !input.isPressed(InputManager::BTN_DOWN)) {
    downHeld = false;
    if (!downFired) {
      lastActivity = now;
      if (onReader()) postAction("page:next");
      else page(+1);
    }
  }
  // Top key: held, a voice note; a short press, home (or the waiting prompt).
  if (input.isPowerButtonPressed() && input.getPowerButtonHeldTime() >= 400) {
    lastActivity = now;
    recordVoice();
    lastActivity = millis();
  } else if (input.wasPressed(InputManager::BTN_CONFIRM)) {
    lastActivity = now;
    show(deck.start, "full", true);
  }
}

void consolePortal() {
  const portal::Outcome o = runPortal();
  Serial.printf("portal: %s %s\n", o.result.c_str(), o.ssid.c_str());
  sync(true);
}
}  // namespace

void setup() {
  hw::beginEarly();  // power latch first: on battery nothing else matters if the board switches off
  ota::bootCheck();  // may roll back to the previous build
  Serial.begin(115200);
  telemetry.wake = hw::wakeReason();
  wakelog::begin(telemetry.wake, static_cast<int>(esp_reset_reason()));
  hw::beginWatchdog();
  rtcWakes++;
  telemetry.otaAt = rtcOtaAt;
  telemetry.otaResult = rtcOtaResult;
  settings.load();
  const bool needWifi = settings.wifi.empty();
  if (needWifi) hw::importCrossmuxWifi();  // SD before the display: they share the SPI bus
  else BoardConfig::releaseSdRail();
  ESP_LOGI(TAG, "Sticky %s, wake %u (%s, reset %d)", STICKY_FW_VERSION, static_cast<unsigned>(rtcWakes),
           telemetry.wake, static_cast<int>(esp_reset_reason()));
  display::begin();
  input.begin();
  hw::beginSensors();
  hw::readTelemetry();

  console::begin({status, [](const std::string& f) { show(f, "full", true); },
                  [] { return checkOta(true); }, consolePortal, [] { return wakelog::text(); }});
  commands::begin({[] { return checkOta(true); }, runPortal, [](const char* text) { display::toast(text); }});

  const bool timerWake = strcmp(telemetry.wake, "timer") == 0;
  if (timerWake && !hw::onExternalPower()) {
    // A timer wake on battery: only redraw if the server's frame changed, then sleep again. A miss
    // (no Wi-Fi, no server) goes straight back to sleep with a short retry, never awake and silent.
    current.name = rtcFrame;
    current.etag = rtcEtag;
    if (!sync(false)) sleepNow();
    checkOta(false);
    if (current.pix == nullptr && deck.start == current.name) sleepNow();  // 304: the glass is right
    // Redrawn: nobody is necessarily there, so only a short grace for a touch before sleeping again.
    lastActivity = lastPoll = millis();
    lastActivity -= kAwakeOnBatteryMs - 8000;
    return;
  } else {
    if (rtcWakes == 1) message("Starting", "Joining Wi-Fi and fetching your Board.");
    current.name.clear();
    sync(true);
    // No saved network in range: open the setup hotspot. On battery only when someone is there
    // (a key or power-on), so a timer wake far from home does not drain the battery.
    if (!serverOk && !net::connected() && !net::sawSavedNetwork()) {
      const portal::Outcome o = runPortal();
      JsonDocument rep;
      rep["cmd"] = "portal";
      rep["ok"] = o.ok;
      rep["result"] = o.result;
      if (sync(true)) {
        std::string json;
        serializeJson(rep, json);
        commands::report(json);
      }
    }
    if (serverOk) checkOta(true);
  }
  lastActivity = lastPoll = millis();
}

void loop() {
  hw::feed();
  console::poll();
  input.update();
  const uint32_t now = millis();

  // Touch
  if (input.hasTouch() && current.pix) {
    const auto tp = input.getTouchPoint();
    int fx = 0, fy = 0;
    if (tp.valid) toFrame(tp.x, tp.y, fx, fy);
    const Gesture g = gestures.update(input.isTouchPressed() && tp.valid, fx, fy, now);
    if (g.type != GestureType::None) {
      lastActivity = now;
      handleGesture(g);
    }
  }
  // A touch that never lifts (a stuck controller, something resting on the glass) must not keep the
  // device awake and silent: polling and sleeping both wait for gestures to finish.
  if (gestures.active() && now - gestures.since() > kGestureStuckMs) {
    ESP_LOGW(TAG, "touch held for %us: ignoring it", static_cast<unsigned>((now - gestures.since()) / 1000));
    gestures.reset();
    holdTarget = nullptr;
  }

  handleKeys(now);

  // Stay current: poll on USB power; on battery, sleep after a quiet minute.
  const bool usb = hw::onExternalPower();
  if (now - lastPoll > (usb ? kPollOnUsbMs : kPollOnBatteryMs) && !gestures.active()) {
    lastPoll = now;
    hw::readTelemetry();
    sync(false, now - lastDraw > kRedrawEveryMs || !usb);
    checkOta(false);
  }
  if (!usb && !gestures.active() && !downHeld && millis() - lastActivity > kAwakeOnBatteryMs) sleepNow();
  delay(10);
}
