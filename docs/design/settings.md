# Settings, phone pages and reaching the Sticky from anywhere

The contract between the server, the phone pages and the firmware for this feature set. Change it
here first, then in code.

## What it adds

- **Settings on the device**: status (Wi-Fi, server, battery, firmware, last update check), Wi-Fi
  networks (scan, add with an on-screen keyboard, forget, test), "check for update now", sound and
  sleep, which pages show, countdowns (add, change the date, delete), QR codes for the phone pages.
- **Phone pages** at `/m/`, opened from a QR on the device: send a photo, write a note, upload a
  book (PDF, EPUB or text) to read, countdowns, calendars (Google secret iCal links), city for the
  weather, pages, sound, sleep, and the same device actions (test Wi-Fi, check for update).
- **Books**: uploaded files become pages in the reader, with a library and saved progress.
- **Anywhere**: the server is also served at a public HTTPS URL through a Cloudflare tunnel. The
  device tries its home (LAN) URL first and falls back to the public one. Phone links in QR codes use
  the public URL, so they work on any network.
- **Setup hotspot**: when the device knows no network in range (or from Settings), it opens its own
  Wi-Fi network and shows two QR codes: one joins it, one opens a page to add a network.

## Settings store (server, `prefs.py`)

`Prefs` in `server/sticky_server/prefs.py`, saved as `<data_dir>/prefs.json` (never committed). `.env`
values are the defaults. Fields: `city`, `lat`, `lon`, `calendars` `[{name, url}]`, `countdowns`
`[{id, title, date: YYYY-MM-DD}]`, `chime` (bool), `sleep_minutes` (int, battery wake interval when
idle), `deck` (enabled pages in order, from `ALL_PAGES`), `phone_key`, `public_url`, `lan_url`.

`/screen/deck` reads `deck`, `chime`, `sleep_minutes` from Prefs. The deck always ends with
`settings` (added by the server, not stored).

## Phone pages (server, `/m/`)

- Auth: `?k=<phone_key>` sets an http-only cookie `sticky_k` (1 year) and redirects to drop the
  query. Every `/m/*` page and `/m/api/*` call needs the cookie or `k`. The device token also works.
  Rotating the key (from phone Settings) logs out every phone.
- `qr.phone_link(prefs, page)` builds the link for a QR. Pages: `""` (home), `photo`, `note`, `book`,
  `countdowns`, `settings`.
- Device actions from the phone are queued with `state.queue_command({...})` and delivered on the
  device's next `/screen/deck` request (see Commands).

## Commands (server to device)

A command is a JSON object with `cmd`:

| cmd | fields | device does | reports |
|---|---|---|---|
| `ota` | | checks the manifest now, installs if newer | `{result}` (the `checkAndInstall` string) |
| `wifi_test` | | reconnects, measures, calls `/healthz` on each server URL | `{ok, ssid, rssi, ip, bssid, channel, lan_ms, public_ms, server}` |
| `wifi_scan` | | scans | `{networks: [{ssid, rssi, secure, saved}]}` |
| `wifi_add` | `ssid`, `pass` | saves the network to NVS (first in the list) | `{ok, saved: [ssid...]}` |
| `wifi_forget` | `ssid` | removes it | `{ok, saved}` |
| `portal` | | opens the setup hotspot | nothing until it leaves |
| `set` | `key`, `value` | sets an NVS setting (`server`, `server2`, `chime`) | `{ok}` |
| `reboot` | | restarts | |

Delivered two ways, the device handles both the same:
- in the `do` list of a `POST /api/action` response: `{"next", "refresh", "do": [...]}`
- in the `do` list of `GET /screen/deck` (commands queued from the phone)

After each command the device posts `POST /api/device/report` with
`{"cmd": "...", ...fields above}` and then shows the action's `next` frame (or refetches the
current frame), so the Settings screen shows the result. The server keeps the last report per cmd
(`state.device_report`, `state.reports()`).

## Telemetry headers (device to server, on every request)

Existing: `X-Sticky-Token`, `X-Sticky-Fw`, `X-Sticky-Battery`, `X-Sticky-Charging`, `X-Sticky-Temp`,
`X-Sticky-Humidity`, `X-Sticky-Rssi`, `X-Sticky-Orient`.

New (values are URL-encoded where they can hold any text):

| Header | Value |
|---|---|
| `X-Sticky-Ssid` | network it is on |
| `X-Sticky-Ip` | its IP |
| `X-Sticky-Wifi-Saved` | saved networks, comma separated, each URL-encoded |
| `X-Sticky-Ota` | last update check result, e.g. `up to date` |
| `X-Sticky-Ota-Age` | minutes since that check |
| `X-Sticky-Wake` | `timer`, `key`, `touch`, `power` |
| `X-Sticky-Usb` | `1` on USB power, else `0` |
| `X-Sticky-Via` | `lan` or `public`: which server URL it is using |
| `X-Sticky-Uptime` | seconds since boot |

## Device frames for Settings (server)

All 800x480 landscape, same editorial style as the rest. Every control is a `data-tap` or
`data-hold`. Anything destructive (forget a network, delete a countdown, reboot) is a hold.

| Frame | Shows | Actions |
|---|---|---|
| `settings` | status block + menu rows | `open:<frame>`, `do:ota`, `do:wifi_test` |
| `settings_wifi` | current network, saved list, scan results | `do:wifi_scan`, `wifi:pick:<ssid>` (opens keyboard for the password), `wifi:forget:<ssid>` (hold), `do:portal` |
| `settings_update` | version, last check, result | `do:ota` |
| `settings_pages` | pages on/off, chime, sleep steps | `page:toggle:<name>`, `chime:toggle`, `sleep:<minutes>` |
| `countdowns` | list with +/- day, week, month | `cd:new` (keyboard), `cd:<id>:+1d`, `-1d`, `+1w`, `-1w`, `+1m`, `-1m`, `cd:<id>:delete` (hold) |
| `qr_phone`, `qr_photo`, `qr_note`, `qr_book` | big QR + one-line label | `back` |
| `keyboard` | text field + keys | `key:<c>`, `key:shift`, `key:123`, `key:back`, `key:space`, `key:ok`, `key:cancel` |
| `library` | books, progress | `book:open:<id>`, `book:delete:<id>` (hold) |

`do:<cmd>` actions turn into a command in the response's `do` list. The keyboard is drawn by the
server, so the firmware needs nothing special for it: each key is a tap, refresh `partial`. The server
keeps the text being edited and what it is for (`wifi password for X`, `countdown title`, `note`).

## Opening Settings on the device

- Swipe to the last page of the deck (always `settings`).
- Or hold Down for one second, from any page.

## Reader

- `POST /api/books` (multipart `file`, token or phone key): PDF (text layer), EPUB, or `.txt`/`.md`.
  Stored in `<data_dir>/books/<id>/`, text extracted, split into pages measured with the reader
  font, so each page fits exactly. Scanned PDFs with no text are refused with a clear message.
- The `reader` frame shows the open book's current page. Swipe up or down, or Up/Down keys on the
  reader, post `page:next` / `page:prev`. Progress is saved per book.
- `library` lists books; the `reader` page is in `ALL_PAGES` and can be added to the deck.

## Firmware

- Server URLs: `server` (LAN, http) and `server2` (public, https with the ESP-IDF certificate
  bundle). Try the one that worked last, then the other. The deck response carries
  `"servers": [lan, public]` and the device saves them when they change.
- Commands, report, telemetry as above.
- Setup hotspot (`portal`): SoftAP `Sticky-XXXX` (last 4 of the MAC) with a random 8-digit password
  shown on the screen, a Wi-Fi QR (`WIFI:T:WPA;S:..;P:..;;`) and a QR for `http://192.168.4.1/`. The page
  lists scanned networks; pick one, type the password, save. Leaves after a save, or after 10 minutes,
  or on any key.
- Opens the portal by itself when no saved network is in range at boot (on USB power at once; on
  battery only on a key or power-on wake, so a timer wake far from home does not drain the battery).
- On battery the device must wake on its timer and on keys. It last went 10 hours without a
  check-in on a 30-minute timer: find and fix why.
