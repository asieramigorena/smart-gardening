"""Bed size configuration, used to turn soil moisture into m3 of water."""
import tempfile
import unittest
from pathlib import Path

from gardening_node.config import ConfigError, load_config

ENV = "IOT_ENDPOINT=x-ats.iot.eu-south-2.amazonaws.com\nTHING_NAME=pi-01\nZONE=bed-1\n"
BED = "SOIL_BED_LENGTH_M=2\nSOIL_BED_WIDTH_M=0.5\nSOIL_BED_DEPTH_M=0.4\n"


def _config(text):
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "node.env").write_text(text)
        return load_config(tmp, environ={})


class WaterVolumeTest(unittest.TestCase):
    def test_volume_is_length_times_width_times_depth(self):
        self.assertAlmostEqual(_config(ENV + BED).soil_bed_volume_m3, 0.4)

    def test_impossible_bed_size_is_a_config_error(self):
        for bed in (BED.replace("0.4", "0"), BED.replace("0.4", "-1"),
                    BED.replace("0.4", "deep"), BED.replace("0.4", "nan")):
            with self.subTest(bed=bed), self.assertRaises(ConfigError):
                _config(ENV + bed)


if __name__ == "__main__":
    unittest.main()
