from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]


class RadioDisabledTests(unittest.TestCase):
    def test_radio_driver_and_routes_are_absent(self):
        source = (ROOT / "src/main.cpp").read_text()
        config = (ROOT / "platformio.ini").read_text()
        ui = (ROOT / "include/web_ui.h").read_text()
        self.assertNotIn("RadioLib.h", source)
        self.assertNotIn("radio.begin(", source)
        self.assertNotIn("radio.transmit(", source)
        self.assertNotIn("startReceive(", source)
        self.assertNotIn("/api/lora/", source)
        self.assertNotIn("/api/radio", source)
        self.assertNotIn("RadioLib", config)
        self.assertNotIn("/api/lora/", ui)
        self.assertNotIn("LoRa adapter", ui)
        self.assertIn('d["lora_enabled"] = false;', source)

    def test_radio_reset_is_asserted_at_boot_and_not_released(self):
        source = (ROOT / "src/main.cpp").read_text()
        setup = source[source.index("void setup()") : source.index("void loop()")]
        self.assertIn("pinMode(12,OUTPUT); digitalWrite(12,LOW);", setup)
        self.assertNotIn("digitalWrite(12,HIGH)", source)

    def test_configured_ssid_is_not_returned_by_api_or_serial(self):
        source = (ROOT / "src/main.cpp").read_text()
        self.assertNotRegex(source, r'd\["ssid"\]\s*=')
        self.assertNotIn('Serial.printf("Wi-Fi: %s', source)


if __name__ == "__main__":
    unittest.main()
