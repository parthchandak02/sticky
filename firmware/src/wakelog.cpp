#include "wakelog.h"

#include <ArduinoJson.h>
#include <esp_attr.h>
#include <esp_system.h>
#include <sys/time.h>

namespace wakelog {
namespace {
constexpr uint32_t kMagic = 0x57414b31;  // 'WAK1'
constexpr uint8_t kSize = 16;

struct Entry {
  uint32_t t;        // monotonic seconds when it woke
  uint32_t awakeMs;  // how long it stayed up
  uint16_t seq;
  uint16_t sleepS;   // what it asked to sleep for (0: never got there)
  uint8_t wake;      // index into kWakes
  uint8_t reset;     // esp_reset_reason_t
  uint8_t result;    // Result
  int8_t battery;    // percent, -1 unknown
};

struct Log {
  uint32_t magic;
  uint16_t seq;      // last sequence number used
  uint16_t sentSeq;  // newest entry already reported
  uint8_t head;      // next slot to write
  uint8_t count;
  uint8_t failStreak;
  uint8_t reportPending;
  Entry e[kSize];
};

// RTC_NOINIT: not cleared by the bootloader on a reset, so a crash or watchdog leaves its trace.
RTC_NOINIT_ATTR Log rtcLog;

constexpr const char* kWakes[] = {"power", "timer", "key", "touch"};
constexpr const char* kResults[] = {"running", "ok", "no_wifi", "no_server", "portal"};
const char* resetName(uint8_t r) {
  static constexpr const char* names[] = {"unknown", "poweron", "ext",      "sw",        "panic",  "int_wdt",
                                          "task_wdt", "wdt",   "deepsleep", "brownout", "sdio",   "usb",
                                          "jtag",     "efuse", "pwr_glitch", "cpu_lockup"};
  return r < sizeof(names) / sizeof(names[0]) ? names[r] : "other";
}

Entry* cur = nullptr;

bool valid() { return rtcLog.magic == kMagic && rtcLog.head < kSize && rtcLog.count <= kSize; }

Entry& at(uint8_t i) {  // i = 0 oldest .. count-1 newest
  return rtcLog.e[(rtcLog.head + kSize - rtcLog.count + i) % kSize];
}
}  // namespace

uint32_t now() {
  timeval tv;
  gettimeofday(&tv, nullptr);
  return static_cast<uint32_t>(tv.tv_sec);
}

void begin(const char* wake, int reset) {
  if (!valid()) {
    memset(&rtcLog, 0, sizeof(rtcLog));
    rtcLog.magic = kMagic;
  }
  // The previous wake never reached the server (or never got to sleep): it counts as a failure.
  if (rtcLog.count) {
    const Entry& last = at(rtcLog.count - 1);
    if (last.result != static_cast<uint8_t>(Result::Ok)) rtcLog.reportPending = 1;
  }
  if (reset != ESP_RST_DEEPSLEEP) rtcLog.reportPending = 1;
  uint8_t w = 0;
  for (uint8_t i = 0; i < sizeof(kWakes) / sizeof(kWakes[0]); i++)
    if (strcmp(kWakes[i], wake) == 0) w = i;
  Entry& e = rtcLog.e[rtcLog.head];
  e = Entry{};
  e.t = now();
  e.seq = ++rtcLog.seq;
  e.wake = w;
  e.reset = static_cast<uint8_t>(reset);
  e.result = static_cast<uint8_t>(Result::Running);
  e.battery = -1;
  cur = &e;
  rtcLog.head = (rtcLog.head + 1) % kSize;
  if (rtcLog.count < kSize) rtcLog.count++;
}

void result(Result r) {
  if (!cur) return;
  if (cur->result == static_cast<uint8_t>(Result::Ok) && r != Result::Portal) return;
  cur->result = static_cast<uint8_t>(r);
}

void sleeping(uint32_t seconds, int battery) {
  if (!cur) return;
  cur->awakeMs = millis();
  cur->sleepS = static_cast<uint16_t>(min<uint32_t>(seconds, 65535));
  cur->battery = static_cast<int8_t>(battery < 0 ? -1 : min(battery, 100));
  if (cur->result == static_cast<uint8_t>(Result::Ok)) {
    rtcLog.failStreak = 0;
  } else if (rtcLog.failStreak < 250) {
    rtcLog.failStreak++;
    rtcLog.reportPending = 1;
  }
}

uint8_t failStreak() {
  // Counted at sleep time; a wake that crashed before sleeping also counts.
  uint8_t n = rtcLog.failStreak;
  if (rtcLog.count >= 2) {
    const Entry& prev = at(rtcLog.count - 2);
    if (prev.sleepS == 0 && prev.result != static_cast<uint8_t>(Result::Ok) && n < 250) n++;
  }
  return n;
}

bool reportDue() { return valid() && rtcLog.reportPending; }

void markSent() {
  rtcLog.reportPending = 0;
  if (cur) rtcLog.sentSeq = cur->seq;
}

std::string json() {
  JsonDocument doc;
  doc["cmd"] = "wakelog";
  doc["now"] = now();
  doc["uptime_ms"] = millis();
  JsonArray arr = doc["entries"].to<JsonArray>();
  for (uint8_t i = 0; i < rtcLog.count; i++) {
    const Entry& e = at(i);
    JsonObject o = arr.add<JsonObject>();
    o["seq"] = e.seq;
    o["t"] = e.t;
    o["wake"] = kWakes[e.wake < 4 ? e.wake : 0];
    o["reset"] = resetName(e.reset);
    o["result"] = kResults[e.result < 5 ? e.result : 0];
    o["awake_ms"] = e.awakeMs;
    o["sleep_s"] = e.sleepS;
    if (e.battery >= 0) o["battery"] = e.battery;
  }
  std::string out;
  serializeJson(doc, out);
  return out;
}

std::string text() {
  std::string out;
  char line[120];
  snprintf(line, sizeof(line), "now %us, fail streak %u, report %s\n", static_cast<unsigned>(now()),
           static_cast<unsigned>(rtcLog.failStreak), rtcLog.reportPending ? "pending" : "sent");
  out += line;
  for (uint8_t i = 0; i < rtcLog.count; i++) {
    const Entry& e = at(i);
    snprintf(line, sizeof(line), "#%u t=%us %s/%s %s awake %ums sleep %us bat %d%%\n", e.seq,
             static_cast<unsigned>(e.t), kWakes[e.wake < 4 ? e.wake : 0], resetName(e.reset),
             kResults[e.result < 5 ? e.result : 0], static_cast<unsigned>(e.awakeMs), e.sleepS, e.battery);
    out += line;
  }
  if (!rtcLog.count) out += "(empty)\n";
  return out;
}

}  // namespace wakelog
