from pathlib import Path
import re
import unittest

ROOT = Path(__file__).parents[1]


class WifiPortalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / "src/main.cpp").read_text()
        cls.page_header = (ROOT / "include/wifi_setup.h").read_text()
        cls.page = re.search(r'R"HTML\((.*?)\)HTML"', cls.page_header, re.S).group(1)

    def test_setup_page_is_small_and_self_contained(self):
        self.assertLess(len(self.page.encode("utf-8")), 4096)
        self.assertNotRegex(self.page, r"<(?:script|link)[^>]+(?:src|href)=['\"]https?://")
        self.assertIn('type="password"', self.page)
        self.assertIn("/setup/networks", self.page)
        self.assertIn("/setup/connect", self.page)
        self.assertIn("Scan for networks", self.page)

    def test_credentials_use_preferences_nvs_and_are_not_disclosed(self):
        self.assertIn('preferenceString("wifi_ssid")', self.source)
        self.assertIn('preferenceString("wifi_password")', self.source)
        self.assertIn('prefs.isKey(key) ? prefs.getString(key) : String()', self.source)
        self.assertIn('prefs.putString("wifi_ssid"', self.source)
        self.assertIn('prefs.putString("wifi_password"', self.source)
        self.assertNotIn("WIFI_SSID", self.source)
        self.assertNotIn("WIFI_PASSWORD", self.source)
        status = self.source[self.source.index("void status()"):self.source.index("void acceptedReply")]
        self.assertNotRegex(status, r'd\["ssid"\]\s*=')
        self.assertNotIn('d["password"]', status)
        self.assertNotIn("Serial.println(password", self.source)
        self.assertNotIn("Serial.printf(\"Wi-Fi password", self.source)

    def test_setup_routes_require_a_client_on_the_provisioning_ap(self):
        gate = self.source[
            self.source.index("bool fromSetupAccessPoint()"):self.source.index("bool safeWifiText(const String& value) {")
        ]
        self.assertIn("provisioningMode", gate)
        self.assertIn("WiFi.getMode() & WIFI_AP", gate)
        self.assertIn("client.remoteIP()", gate)
        self.assertIn("client.localIP()", gate)
        self.assertIn('server.on("/setup/networks",HTTP_GET,wifiNetworks)', self.source)
        self.assertIn('server.on("/setup/connect",HTTP_POST,saveWifiConfig,readHttpBody)', self.source)

    def test_boot_reads_nvs_and_falls_back_to_setup_ap(self):
        boot = self.source[self.source.index("void startWifi()"):self.source.index("void setup()")]
        self.assertLess(boot.index('preferenceString("wifi_ssid")'), boot.index("WiFi.begin("))
        self.assertIn("paper::WIFI_CONNECT_TIMEOUT_MS", boot)
        self.assertIn("paper::shouldStartSetupAp", boot)
        self.assertIn("startSetupAccessPoint()", boot)

    def test_setup_password_is_independent_and_shown_on_provisioning_display(self):
        self.assertIn('apPassword=preferenceString("setup_password")', self.source)
        self.assertIn('prefs.putString("setup_password",apPassword)', self.source)
        self.assertNotIn("apPassword=apiToken.substring", self.source)
        self.assertIn('password["text"] = String("Password: ") + apPassword;', self.source)
        self.assertIn('address["text"] = "Open http://192.168.4.1";', self.source)


if __name__ == "__main__":
    unittest.main()
