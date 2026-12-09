from pathlib import Path
import unittest


ROOT = Path(__file__).parents[1]
BOARD_HEADER = (ROOT / "include" / "board_screen.h").read_text(encoding="utf-8")
SOURCE = (ROOT / "src" / "main.cpp").read_text(encoding="utf-8")


class DisplayPresentationTests(unittest.TestCase):
    def test_only_heltec_paper_uses_the_reversed_landscape_rotation(self):
        trmnl = BOARD_HEADER[:BOARD_HEADER.index("#elif defined(WIRELESS_TRACKER)")]
        heltec = BOARD_HEADER[BOARD_HEADER.index("#else\n#include <heltec-eink-modules.h>"):]
        self.assertIn("setRotation(0);", trmnl)
        self.assertIn("setRotation(3);", heltec)

    def test_heltec_boot_splash_keeps_model_on_one_smaller_line(self):
        boot_start = SOURCE.index("JsonDocument banner;")
        boot_end = SOURCE.index("String boot;serializeJson", boot_start)
        heltec_boot = SOURCE[boot_start:boot_end]
        self.assertIn('title["text"] = provisioningMode ? "WI-FI SETUP" : "HELTEC PAPER";', heltec_boot)
        self.assertIn('model["text"] = BOARD_MODEL;', heltec_boot)
        self.assertIn('model["size"] = 1;', heltec_boot)
        self.assertIn('model["wrap"] = false;', heltec_boot)
        self.assertIn('address["text"] = WiFi.localIP().toString();', heltec_boot)


if __name__ == "__main__":
    unittest.main()
