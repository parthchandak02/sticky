# Sticky firmware

Our own firmware for the Seeed reTerminal Sticky. It replaces the CrossMux fork.

## Idea

The server draws every screen. The device is a fast, careful terminal for it:

- it shows what the server sends, with the right refresh;
- it turns touches, buttons, rotation and voice into events and sends them;
- it sleeps whenever it can, and updates itself over the air.

New screens, new pages and new behaviour ship as server changes. Firmware changes are for hardware
and protocol, and they arrive over the air too.

## Hardware (from the FreeInk SDK's Sticky profile)

| Part | Chip | Notes |
|---|---|---|
| SoC | ESP32-S3R8 | 8 MB PSRAM, 32 MB flash |
| Display | SSD1677, 800x480, 4 grays | 24-pin FPC; full refresh about 1.5 s, partial about 0.3 s (1-bit) |
| Touch | GT911 | own I2C bus, active-high TOUCH_EN, digitizer rotated against the panel |
| Buttons | AI, Up, Down | plus reset |
| Mic | PDM | I2S PDM RX |
| Buzzer | LEDC tone on GPIO48 | no speaker |
| Sensors | PCF8563 RTC, SHT40 temp/humidity, LSM6DS3TR-C IMU | shared sensor I2C bus |
| Battery | BQ27220 fuel gauge, BQ25616 charger, 750 mAh | gauge SCL is GPIO0 (strapping pin) |
| Power | 74AHC1G79 latch | drive PWR_HOLD (GPIO45) and PWR_LOCK (GPIO46) high at start; release to power off |
| USB | WCH bridge to UART0 | flashing and logs |
| SD | shared SPI with the panel | not needed by this firmware |

## Building blocks

- **FreeInk SDK** (MIT, `Free-Ink/freeink-sdk`, pinned as a submodule): panel driver and waveforms, touch,
  buttons, mic, buzzer, sensors, gauge. It is the same layer that runs the Sticky under CrossMux today.
- **PlatformIO** with Arduino on ESP-IDF, as CrossMux builds it on the Mac mini.
- **Our code** (`firmware/src/`): the app. About 2,000 to 3,000 lines when done.

## Protocol (server side already exists)

| Device does | Endpoint |
|---|---|
| Ask what to show and how | `GET /screen/deck` (pages, sleep time, chime, config) |
| Fetch a frame | `GET /screen/{frame}.bmp?bits=2` (96 KB, native 2-bit) |
| Fetch its touch map | `GET /screen/{frame}.json` (tap and hold areas) |
| Report a tap, hold, swipe or button | `POST /api/action` -> `{next, refresh}` |
| Upload a voice note | `POST /api/voice`, then `GET /api/voice/{id}` |
| Check for firmware | `GET /firmware/sticky.json` |

Every request carries `X-Sticky-Token`, `X-Sticky-Fw`, `X-Sticky-Battery`, and the room
temperature and humidity, so the server can show them.

Added for Settings (contract: `docs/design/settings.md`):

| Device does | How |
|---|---|
| Two server URLs | `server` (LAN, http) and `server2` (public, https, ESP-IDF certificate bundle). Last good one first, then the other; the winner is kept in RTC and NVS. Learned from the deck's `"servers": [lan, public]` |
| Commands | `do` list in `/api/action` and `/screen/deck`: `ota`, `wifi_test`, `wifi_scan`, `wifi_add`, `wifi_forget`, `portal`, `set`, `reboot`; each posts `POST /api/device/report`, then the frame is shown again |
| More telemetry | `X-Sticky-Ssid`, `-Ip`, `-Wifi-Saved`, `-Ota`, `-Ota-Age`, `-Wake`, `-Usb`, `-Via`, `-Uptime` on every request |
| Wake log | last 16 wakes in RTC memory (survives sleep, crashes and resets): why it woke, what it reached, time awake, sleep asked, battery. Sent once as `{"cmd":"wakelog","entries":[...]}` after a reset or after any wake that missed the server; `wakelog` on the console |
| Setup hotspot | `Sticky-XXXX`, random 8-digit password, two QR codes and the password on the panel, captive page at `http://192.168.4.1/`; leaves after a save, 10 idle minutes or any key |
| Keys | hold Down 1 s: `settings`. On `reader`: swipe up/down and Up/Down post `page:next` / `page:prev` |

Frames are cached by ETag, so an unchanged screen costs one small request and no refresh.

## Flexibility: what the server can change without new firmware

- The page deck, its order, and which page to show after any action.
- Refresh choice per frame (full or partial) and how often to force a clean full refresh.
- Wake interval, quiet hours, and urgent wake (a permission prompt shortens the sleep).
- Chime on or off, and which events chime.
- Hold length and the hold progress ring position (sent with the touch map).
- Swipe and button targets per frame.
- Orientation per frame (portrait reader).

Device-side settings live in NVS and can be set over USB serial (`wifi add|forget|scan|test|list`,
`server`, `server2`, `token`, `chime off`, `portal`, `wakelog`, `status`) or pushed from the server
(`set`, `wifi_add`, `wifi_forget`, the deck's `servers`).

## Interaction model

| Input | Device does |
|---|---|
| Tap | finds the smallest hotspot under the finger, posts its action |
| Hold | draws the ring locally with 1-bit partial refreshes, posts on completion; letting go early does nothing |
| Swipe left or right | next or previous page in the deck |
| Swipe up or down | frame's own scroll action (photos, reader) |
| Up, Down | same as swipes |
| AI button held | records from the mic into PSRAM; on release uploads and shows the result |
| Turned to portrait | posts `orient:portrait`, the server answers with the reader |
| Idle | sleeps; wakes on a button, on touch, or on the timer |

Feedback is instant even when the server is slow: a touched control gets a small partial-refresh
mark at once, then the next frame arrives.

## Power

- On battery: deep sleep between refreshes. Wake on the timer (server decides, default 30 min,
  shorter while Claude sessions are active), on any button, or on touch.
- On USB power: stay awake and long-poll, so a permission prompt shows within seconds.
- A full clean refresh every N partial ones, against ghosting.

## Updates and safety

- Two app slots (A/B). A new build runs once on trial; it marks itself good only after it has drawn
  a frame from the server. If it crashes or cannot reach the server three times, the bootloader
  rolls back to the last good build.
- A version that failed once is never retried.
- Every update is checked: ESP image checksum, SHA-256 from the manifest, and a board tag.
- Holding Up while powering on stays on the last good build and skips updates (recovery).
- Before the first flash, the whole 32 MB flash is backed up, so CrossMux can be restored exactly.
- Only the first install uses USB. Everything after it is over the air.

## Status (2026-11-17)

Settings build (not yet on the device): commands, report, telemetry, two server URLs with HTTPS,
setup hotspot, Down-hold for Settings, reader paging, wake log. Sleep hardening after the device went
10 hours without a check-in on a 30-minute timer:

- The power latch (GPIO45/46) is set before its hold is released, then held high while awake too, so
  it also survives `esp_restart()` (OTA, rollback, a crash or the watchdog).
- Nothing can keep it awake and silent: a 90 s task watchdog; a touch that never lifts is dropped
  after 20 s (it used to block both polling and sleep); the wait for keys before sleep gives up after
  2 s and leaves a still-pressed key out of the wake mask (it used to wait forever).
- The timer is always armed, clamped to 20 s .. 3 h. A wake that misses the server sleeps at once and
  retries after 1, 2, 4 ... minutes, never longer than the normal interval. A timer wake that redraws
  stays up 8 s, not 60. Update checks every 6 hours by the RTC clock, not on every wake.
- To verify on the device: `wakelog` on the console, or the server's last `wakelog` report.

## Status (2026-11-15)

Flashed on the Sticky (SSD1677 panel) and updated itself over the air once (`os-6634b2f0`).
Verified on the device: boot, panel, Wi-Fi imported from CrossMux, deck and Board from the Mac mini
server, gray overlay drawing, sensors (SHT40, IMU, gauge), serial console, OTA with trial boot and
mark-good. Not yet verified by hand: touch gestures, hold-to-allow, keys, voice, deep sleep on battery,
rollback after a bad build.

Restore CrossMux exactly: `esptool.py --chip esp32s3 -p <port> -b 230400 write-flash 0 ~/sticky-backups/crossmux-867be17b-full-32MB.bin`
(sha256 c8e7e62d8f12295953c04dc57802d86c2733c5730feff33b8ecb92f8040e15f9, on the Mac mini).

Ship an update: `pio run` on the Mac mini, then in the server checkout
`uv run python scripts/publish_firmware.py <build dir> --channel sticky-os`. The device installs it on its next
boot or update check (every 6 hours), or type `ota` on the serial console.

## Phases

| # | What | Done when |
|---|---|---|
| 0 | Back up the flash; project skeleton; display, buttons, power latch, serial console | A test screen draws and buttons log |
| 1 | Wi-Fi (several networks), settings in NVS, fetch and draw frames, deck navigation | The live Board shows and Up/Down change pages |
| 2 | OTA with rollback and the server manifest | A build installs itself from the server and survives a bad one |
| 3 | Touch: taps, holds with the local ring, swipes; actions | Allow a Claude prompt from the device |
| 4 | Voice: PDM recording, upload, result screen | A spoken task lands in notes |
| 5 | Power: deep sleep, wake sources, USB-powered long-poll, chime, sensors, battery | Days on battery, prompts in seconds on USB |
| 6 | Rotation and the reader; offline cache of the last frames | Turn it and read; it shows the last page without Wi-Fi |

Phase 2 comes before touch on purpose: once OTA works, every later phase ships without a cable.
