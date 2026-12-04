import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from PIL import Image

spec = importlib.util.spec_from_file_location("paper", Path(__file__).parents[1] / "tools/paper.py")
paper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(paper)


class ClientTests(unittest.TestCase):
    def test_paper_image_padding_and_polarity(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "paper.png"
            image = Image.new("RGB", (250, 122), "white")
            image.putpixel((0, 0), (0, 0, 0))
            image.putpixel((249, 121), (0, 0, 0))
            image.save(path)
            frame = paper.image_frame(path)
            self.assertEqual(len(frame), 3904)
            self.assertEqual(frame[0], 0x80)
            self.assertEqual(frame[-1], 0x40)
            self.assertEqual(sum(byte.bit_count() for byte in frame), 2)

    def test_tracker_frame_size_and_edges(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tracker.png"
            image = Image.new("RGB", (160, 80), "white")
            image.putpixel((0, 0), (0, 0, 0))
            image.putpixel((159, 79), (0, 0, 0))
            image.save(path)
            frame = paper.image_frame(path, 160, 80)
            self.assertEqual(len(frame), 1600)
            self.assertEqual((frame[0], frame[-1]), (0x80, 0x01))
            self.assertEqual(sum(byte.bit_count() for byte in frame), 2)

    def test_cli_has_no_radio_or_lora_commands(self):
        result = subprocess.run(
            [sys.executable, str(Path(__file__).parents[1] / "tools/paper.py"), "--help"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertNotIn("lora", result.stdout.lower())
        self.assertNotIn("radio", result.stdout.lower())

    def test_rejects_impossible_image_dimensions(self):
        with self.assertRaises(ValueError):
            paper.image_frame("unused.png", 10000, 10000)


if __name__ == "__main__":
    unittest.main()
