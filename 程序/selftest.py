"""Offline checks only. No device, navigation process, or recorded samples."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from field_code import CODES
from rx_tools import check, save


class CaptureTest(unittest.TestCase):
    def test_code_table(self):
        self.assertEqual(CODES.shape, (63, 2046))
        self.assertEqual(set(np.unique(CODES)), {-1, 1})

    def test_recording_checks(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            rx = folder / "rx"
            rx.mkdir()
            n = 8000
            save(folder / "field.json", dict(band="B1I", seconds=0.001, gain_db=60))
            save(rx / "summary.json", dict(
                status="complete", window_complete=True, valid_samples=n,
                expected_samples=n, actual_freq=1559598000, actual_rate=8000000,
                actual_gain=60, actual_bandwidth=8000000, events={}))
            (rx / "events.jsonl").touch()
            iq = rx / "raw.sc16"
            data = np.arange(n * 2, dtype="<i2").tobytes()
            for desc, payload, expected in (
                ("complete", data, "PASS"),
                ("truncated", data[:-4], "RETAKE"),
                ("constant", bytes(n * 4), "RETAKE"),
                ("near full scale", b"\xff\x7f" + data[2:], "REVIEW"),
            ):
                with self.subTest(case=desc):
                    iq.write_bytes(payload)
                    self.assertEqual(check(folder)["result"], expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
