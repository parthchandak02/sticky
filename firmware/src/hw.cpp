#include "hw.h"

#include <ArduinoJson.h>
#include <BatteryMonitor.h>
#include <BoardConfig.h>
#include <Buzzer.h>
#include <EnvironmentSensor.h>
#include <Imu.h>
#include <PowerManager.h>
#include <SDCardManager.h>
#include <driver/gpio.h>
#include <esp32-hal-log.h>
#include <esp_mac.h>
#include <esp_sleep.h>
#include <esp_task_wdt.h>
#include <mbedtls/base64.h>

#include "net.h"
#include "settings.h"
#include "wakelog.h"

namespace hw {
namespace {
constexpr const char* TAG = "hw";
constexpr int PIN_CHARGE_STATE = 40;  // LOW while charging
BatteryMonitor battery;
freeink::Buzzer buzzer;
freeink::EnvironmentSensor env;
freeink::Imu imu;
bool envOk = false, imuOk = false, buzzerOk = false;
bool wdtOn = false;
constexpr gpio_num_t kLatch[] = {GPIO_NUM_45, GPIO_NUM_46};  // PWR_HOLD, PWR_LOCK
constexpr int kKeys[] = {4, 5, 6};                           // top (AI/power), up, down; active low

// Drive the power latch high and hold it there. Setting the level and the driver first, while the pad
// may still be held from deep sleep, means releasing the hold can never glitch the latch low.
void assertLatch() {
  for (const gpio_num_t g : kLatch) {
    gpio_set_level(g, 1);
    gpio_set_direction(g, GPIO_MODE_OUTPUT);
  }
}
}  // namespace

void beginEarly() {
  assertLatch();
  BoardConfig::holdPowerRails();  // releases the holds, drives both high, enables the charger
  // Keep the latch frozen high while awake too: survives esp_restart() (OTA, rollback) and any
  // library that touches the pin by mistake.
  for (const gpio_num_t g : kLatch) gpio_hold_en(g);
  pinMode(PIN_CHARGE_STATE, INPUT_PULLUP);
}

void beginWatchdog() {
  esp_task_wdt_config_t c = {};
  c.timeout_ms = 90000;
  c.idle_core_mask = 1 << 0;
  c.trigger_panic = true;
  if (esp_task_wdt_reconfigure(&c) != ESP_OK && esp_task_wdt_init(&c) != ESP_OK) {
    ESP_LOGW(TAG, "watchdog not available");
    return;
  }
  wdtOn = esp_task_wdt_add(nullptr) == ESP_OK;
}

void feed() {
  if (wdtOn) esp_task_wdt_reset();
}

void beginSensors() {
  envOk = env.begin();
  imuOk = imu.begin();
  buzzerOk = buzzer.begin();
  ESP_LOGI(TAG, "sensors: sht40 %s, imu %s", envOk ? "ok" : "missing", imuOk ? "ok" : "missing");
}

void readTelemetry() {
  const auto st = battery.readStatus();
  if (st.percentageKnown) telemetry.battery = st.percentage;
  telemetry.charging = (st.chargingKnown && st.charging) || digitalRead(PIN_CHARGE_STATE) == LOW;
  // Full battery on a charger: the gauge reads 100% and the charger has stopped. Treat as plugged in.
  telemetry.usb = telemetry.charging || telemetry.battery >= 99;
  float t, rh;
  if (envOk && env.read(t, rh)) {
    telemetry.tempC = t;
    telemetry.humidity = rh;
  }
  if (imuOk) {
    freeink::Imu::Sample s;
    if (imu.read(s)) telemetry.orient = fabsf(s.ay) > fabsf(s.ax) + 0.3f ? "portrait" : "landscape";
  }
}

bool onExternalPower() { return telemetry.usb; }

void chime() {
  if (!buzzerOk || !settings.chime) return;
  buzzer.tone(1568, 70);
  delay(110);
  buzzer.tone(2093, 90);
  delay(120);
  buzzer.noTone();
}

void sleepFor(uint32_t seconds) {
  if (seconds < kMinSleepS) seconds = kMinSleepS;
  if (seconds > kMaxSleepS) seconds = kMaxSleepS;
  wakelog::sleeping(seconds, telemetry.battery);
  net::off();
  // Keep the power latch high through deep sleep, or the board switches itself off.
  assertLatch();
  for (const gpio_num_t g : kLatch) gpio_hold_en(g);
  freeink::PowerManager::powerDownRailsForSleep();

  // Wait (briefly: never forever) for the keys to be let go, then wake on any key that is up. A key
  // that still reads pressed is left out, so a stuck key or a pressed case cannot wake us straight
  // back up in a loop; the timer still brings the device back.
  for (const int k : kKeys) pinMode(k, INPUT_PULLUP);
  const uint32_t t0 = millis();
  auto anyDown = [] {
    for (const int k : kKeys)
      if (digitalRead(k) == LOW) return true;
    return false;
  };
  while (anyDown() && millis() - t0 < 2000) delay(20);
  uint64_t mask = 0;
  for (const int k : kKeys)
    if (digitalRead(k) == HIGH) mask |= 1ULL << k;
  if (mask) freeink::PowerManager::armWakeOnPins(mask, true);
  else ESP_LOGW(TAG, "every key reads pressed: waking on the timer only");

  // Always the timer, whatever else is armed.
  if (esp_sleep_enable_timer_wakeup(static_cast<uint64_t>(seconds) * 1000000ULL) != ESP_OK) {
    ESP_LOGE(TAG, "timer wake rejected for %us, using 30 min", static_cast<unsigned>(seconds));
    esp_sleep_enable_timer_wakeup(1800ULL * 1000000ULL);
  }
  ESP_LOGI(TAG, "sleeping %us (keys 0x%02x)", static_cast<unsigned>(seconds), static_cast<unsigned>(mask >> 4));
  Serial.flush();
  freeink::PowerManager::deepSleep();
}

bool wokeByTimer() { return esp_sleep_get_wakeup_cause() == ESP_SLEEP_WAKEUP_TIMER; }
bool wokeByButton() { return esp_sleep_get_wakeup_cause() == ESP_SLEEP_WAKEUP_EXT1; }

const char* wakeReason() {
  switch (esp_sleep_get_wakeup_cause()) {
    case ESP_SLEEP_WAKEUP_TIMER: return "timer";
    case ESP_SLEEP_WAKEUP_EXT1: {
      const uint64_t pins = esp_sleep_get_ext1_wakeup_status();
      return (pins & ((1ULL << 4) | (1ULL << 5) | (1ULL << 6))) || pins == 0 ? "key" : "touch";
    }
    case ESP_SLEEP_WAKEUP_EXT0:
    case ESP_SLEEP_WAKEUP_GPIO: return "key";
    default: return "power";
  }
}

int importCrossmuxWifi() {
  if (!SdMan.begin()) {
    ESP_LOGW(TAG, "no SD card");
    return 0;
  }
  const String text = SdMan.readFile("/.crosspoint/wifi.json");
  SdMan.shutdown();
  if (text.isEmpty()) return 0;
  JsonDocument doc;
  if (deserializeJson(doc, text)) return 0;
  uint8_t key[6] = {0};
  esp_efuse_mac_get_default(key);  // CrossMux XORs passwords with the factory MAC
  int added = 0;
  for (JsonObjectConst n : doc["credentials"].as<JsonArrayConst>()) {
    const char* ssid = n["ssid"] | "";
    const char* obf = n["password_obf"] | "";
    std::string pass;
    if (*obf) {
      size_t outLen = 0;
      unsigned char buf[128];
      if (mbedtls_base64_decode(buf, sizeof(buf), &outLen, reinterpret_cast<const unsigned char*>(obf), strlen(obf)) == 0) {
        for (size_t i = 0; i < outLen; i++) buf[i] ^= key[i % 6];
        pass.assign(reinterpret_cast<char*>(buf), outLen);
      }
    } else {
      pass = n["password"] | "";  // older plain files
    }
    if (*ssid && settings.addWifi(ssid, pass)) added++;
  }
  if (added) settings.save();
  ESP_LOGI(TAG, "imported %d Wi-Fi network(s) from CrossMux", added);
  return added;
}

}  // namespace hw
