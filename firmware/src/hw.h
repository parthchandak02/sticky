// Board services: power latch, battery, room sensor, orientation, buzzer, deep sleep, CrossMux Wi-Fi import.
#pragma once

#include <Arduino.h>

namespace hw {

void beginEarly();   // first thing in setup(): power latch, SD rail
// Watchdog for the main task: a hang anywhere (I2C, Wi-Fi, TLS, a stuck loop) resets the chip instead of
// leaving it awake and silent. Long loops call feed().
void beginWatchdog();
void feed();
void beginSensors();  // gauge, SHT40, IMU, buzzer
void readTelemetry();  // fills ::telemetry (battery, charging, usb, temperature, humidity, orientation)
bool onExternalPower();  // best guess: charging, or full and not discharging (from the last readTelemetry)
void chime();          // two short notes
// Deep sleep until a button or the timer. The timer is always armed; seconds is clamped to
// [kMinSleepS, kMaxSleepS]. Never returns.
constexpr uint32_t kMinSleepS = 20;
constexpr uint32_t kMaxSleepS = 3 * 3600;
[[noreturn]] void sleepFor(uint32_t seconds);
bool wokeByTimer();
bool wokeByButton();
const char* wakeReason();  // "timer", "key", "touch" or "power" (power-on, reset, crash)
// Copy Wi-Fi networks saved by CrossMux on the SD card into our settings. Returns how many.
int importCrossmuxWifi();

}  // namespace hw
