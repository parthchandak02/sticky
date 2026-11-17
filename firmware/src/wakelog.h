// A small log of the last wakes, kept in RTC memory that survives deep sleep, crashes and resets
// (not a power loss). It answers "why did the device go quiet?": every wake records why it woke, what
// it managed, how long it stayed up and how long it then asked to sleep.
#pragma once

#include <Arduino.h>

#include <string>

namespace wakelog {

// What a wake achieved. Stored as a byte; keep the order.
enum class Result : uint8_t {
  Running = 0,  // still awake, or it never got to sleep (crash, watchdog, brownout, power loss)
  Ok,           // reached the server
  NoWifi,       // could not join any saved network
  NoServer,     // joined Wi-Fi, but no server URL answered
  Portal,       // spent the wake in the setup hotspot
};

// Call once, early in setup(). Starts a new entry for this wake.
// wake: "timer", "key", "touch", "power" (power-on or reset). reset: esp_reset_reason().
void begin(const char* wake, int reset);
// The current wake reached the server (or failed in a known way). Later calls overwrite earlier ones,
// except that Ok is never downgraded.
void result(Result r);
// Just before deep sleep: how long it asks to sleep. Also fills in battery and time awake.
void sleeping(uint32_t seconds, int battery);

// True once after a reset or power-on (not a deep-sleep wake), and whenever a wake since the last
// report did not reach the server: the caller sends a report and calls markSent().
bool reportDue();
void markSent();

// {"cmd":"wakelog","now":..,"entries":[...]} oldest first.
std::string json();
// Human-readable, newest last, for the serial console.
std::string text();
// Consecutive wakes that failed to reach the server (for the retry backoff).
uint8_t failStreak();
// Seconds on the monotonic clock (keeps counting through deep sleep; restarts at power-on).
uint32_t now();

}  // namespace wakelog
