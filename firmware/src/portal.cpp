#include "portal.h"

#include <DNSServer.h>
#include <WebServer.h>
#include <WiFi.h>
#include <esp32-hal-log.h>
#include <esp_mac.h>
#include <esp_random.h>

#include <memory>
#include <vector>

#include "display.h"
#include "hw.h"
#include "net.h"
#include "settings.h"

namespace portal {
namespace {
constexpr const char* TAG = "portal";
constexpr uint32_t kIdleMs = 10UL * 60 * 1000;

std::string html(const std::string& s) {
  std::string o;
  for (const char c : s) {
    switch (c) {
      case '&': o += "&amp;"; break;
      case '<': o += "&lt;"; break;
      case '>': o += "&gt;"; break;
      case '"': o += "&quot;"; break;
      case '\'': o += "&#39;"; break;
      default: o += c;
    }
  }
  return o;
}

// WIFI: QR payloads escape \ ; , : and ".
std::string wifiEscape(const std::string& s) {
  std::string o;
  for (const char c : s) {
    if (c == '\\' || c == ';' || c == ',' || c == ':' || c == '"') o += '\\';
    o += c;
  }
  return o;
}

const char kHead[] =
    "<!doctype html><html><head><meta charset=utf-8>"
    "<meta name=viewport content='width=device-width,initial-scale=1'><title>Sticky Wi-Fi</title><style>"
    "body{font:17px -apple-system,system-ui,sans-serif;margin:0;padding:20px;max-width:480px;color:#111}"
    "h1{font-size:24px;margin:0 0 4px}p{color:#555;margin:0 0 16px}"
    "label.n{display:flex;justify-content:space-between;align-items:center;padding:12px;border:1px solid #ccc;"
    "border-radius:10px;margin:6px 0}label.n input{margin-right:10px}label.n span{flex:1}"
    "small{color:#777}input[type=text],input[type=password]{width:100%;box-sizing:border-box;font-size:17px;"
    "padding:12px;border:1px solid #999;border-radius:10px;margin:6px 0 14px}"
    "button{width:100%;padding:14px;font-size:18px;border:0;border-radius:10px;background:#111;color:#fff}"
    "a{color:#111}.msg{padding:12px;border-radius:10px;background:#eee;margin:0 0 16px}"
    "</style></head><body>";

struct State {
  std::vector<net::ScanResult> networks;
  std::string status = "Waiting for you to pick a network.";
  std::string pendingSsid, pendingPass;
  bool pending = false;
  uint32_t lastUse = 0;
};

std::string page(const State& st) {
  std::string o = kHead;
  o += "<h1>Sticky Wi-Fi</h1><p>Pick the network the Sticky should use, type its password, save.</p>";
  o += "<div class=msg>" + html(st.status) + "</div>";
  o += "<form method=post action=/save>";
  for (const auto& n : st.networks) {
    o += "<label class=n><input type=radio name=ssid value=\"" + html(n.ssid) + "\"><span>" + html(n.ssid) +
         (settings.hasWifi(n.ssid) ? " <small>saved</small>" : "") + "</span><small>" +
         (n.secure ? "" : "open ") + std::to_string(n.rssi) + " dBm</small></label>";
  }
  if (st.networks.empty()) o += "<p>No networks found. Type the name below, or <a href=/rescan>scan again</a>.</p>";
  o += "<p><small>Not listed (hidden)? Type its name:</small></p>"
       "<input type=text name=other autocapitalize=none autocorrect=off placeholder='Network name'>"
       "<input type=password name=pass placeholder='Password (empty for an open network)'>"
       "<button type=submit>Save and connect</button></form>"
       "<p style='margin-top:16px'><a href=/rescan>Scan again</a></p></body></html>";
  return o;
}
}  // namespace

Outcome run(const std::function<bool()>& anyKey) {
  Outcome out;
  State st;
  net::off();
  WiFi.mode(WIFI_STA);
  st.networks = net::scan();

  uint8_t mac[6] = {0};
  esp_efuse_mac_get_default(mac);
  char ssid[16], pass[9];
  snprintf(ssid, sizeof(ssid), "Sticky-%02X%02X", mac[4], mac[5]);
  for (int i = 0; i < 8; i++) pass[i] = static_cast<char>('0' + esp_random() % 10);
  pass[8] = 0;

  const IPAddress ip(192, 168, 4, 1);
  WiFi.mode(WIFI_AP_STA);
  WiFi.softAPConfig(ip, ip, IPAddress(255, 255, 255, 0));
  if (!WiFi.softAP(ssid, pass)) {
    ESP_LOGE(TAG, "soft AP failed");
    out.result = "failed";
    return out;
  }
  ESP_LOGI(TAG, "hotspot %s up", ssid);
  DNSServer dns;
  dns.setErrorReplyCode(DNSReplyCode::NoError);
  dns.start(53, "*", ip);
  std::unique_ptr<WebServer> web(new WebServer(80));

  const std::string joinQr = "WIFI:T:WPA;S:" + wifiEscape(ssid) + ";P:" + wifiEscape(pass) + ";;";
  display::portal(ssid, pass, joinQr.c_str(), "http://192.168.4.1/", "Waiting for a phone to join.");

  st.lastUse = millis();
  auto sendPage = [&] {
    st.lastUse = millis();
    web->sendHeader("Cache-Control", "no-store");
    web->send(200, "text/html", page(st).c_str());
  };
  web->on("/", HTTP_GET, sendPage);
  web->on("/rescan", HTTP_GET, [&] {
    st.networks = net::scan();
    st.lastUse = millis();
    web->sendHeader("Location", "/");
    web->send(302, "text/plain", "");
  });
  web->on("/save", HTTP_POST, [&] {
    std::string name = web->arg("other").c_str();
    while (!name.empty() && name.back() == ' ') name.pop_back();
    if (name.empty()) name = web->arg("ssid").c_str();
    if (name.empty()) {
      st.status = "Pick a network or type its name.";
      sendPage();
      return;
    }
    st.pendingSsid = name;
    st.pendingPass = web->arg("pass").c_str();
    st.pending = true;
    st.status = "Saved " + name + ". Connecting... watch the Sticky's screen; this page may lose its connection.";
    sendPage();
  });
  // Captive-portal probes (Apple, Android, Windows) and anything else: send them to the page.
  web->onNotFound([&] {
    st.lastUse = millis();
    web->sendHeader("Location", "http://192.168.4.1/");
    web->send(302, "text/plain", "");
  });
  web->begin();

  bool clientSeen = false;
  while (true) {
    hw::feed();
    dns.processNextRequest();
    web->handleClient();
    if (!clientSeen && WiFi.softAPgetStationNum() > 0) {
      clientSeen = true;
      st.lastUse = millis();
      display::portalStatus("Phone joined. Scan 2, or open 192.168.4.1.");
    }
    if (st.pending) {
      st.pending = false;
      delay(300);  // let the reply reach the phone
      for (int i = 0; i < 20; i++) {
        web->handleClient();
        delay(10);
      }
      display::portalStatus(("Connecting to " + st.pendingSsid + "...").c_str());
      const std::vector<WifiNet> before = settings.wifi;
      settings.addWifi(st.pendingSsid, st.pendingPass);
      WiFi.begin(st.pendingSsid.c_str(), st.pendingPass.c_str());
      const uint32_t until = millis() + 20000;
      while (WiFi.status() != WL_CONNECTED && millis() < until) {
        dns.processNextRequest();
        web->handleClient();
        hw::feed();
        delay(20);
      }
      if (WiFi.status() == WL_CONNECTED) {
        settings.save();
        out.ok = true;
        out.result = "joined";
        out.ssid = st.pendingSsid;
        st.status = "Connected to " + st.pendingSsid + ". The Sticky is back to normal; you can leave this page.";
        display::portalStatus(("Connected to " + st.pendingSsid + ". Back to normal in a moment.").c_str());
        const uint32_t linger = millis() + 4000;  // let the page show the result
        while (millis() < linger) {
          dns.processNextRequest();
          web->handleClient();
          delay(20);
        }
        break;
      }
      settings.wifi = before;  // a network that does not join is not kept
      WiFi.disconnect(false, false);
      st.status = "Could not join " + st.pendingSsid + ". Check the password and try again.";
      display::portalStatus(("Could not join " + st.pendingSsid + ". Check the password.").c_str());
      st.lastUse = millis();
    }
    if (anyKey()) {
      out.result = "key";
      break;
    }
    if (millis() - st.lastUse > kIdleMs) {
      out.result = "timeout";
      break;
    }
    delay(5);
  }
  web->stop();
  dns.stop();
  WiFi.softAPdisconnect(true);
  WiFi.mode(WIFI_STA);
  ESP_LOGI(TAG, "left: %s", out.result.c_str());
  return out;
}

}  // namespace portal
