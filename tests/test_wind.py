import math
import unittest
from collector.wind_collector import WindDecoder


def frame(pgn, data, source=2):
    return '12:00:00.000 R %08X %s' % ((2 << 26) | (pgn << 8) | source, data.hex(' '))


def wind(speed, angle, reference):
    return bytes([255]) + round(speed / .01).to_bytes(2, 'little') + round(math.radians(angle) / .0001).to_bytes(2, 'little') + bytes([248 | reference, 255, 255])


class WindTests(unittest.TestCase):
    def test_true_north_and_wrap(self):
        d = WindDecoder()
        d.feed(frame(130306, wind(5, 359, 0)))
        d.feed(frame(130306, wind(5, 1, 0)))
        sample = d.sample('2026-12-01T12:00:00Z')
        self.assertAlmostEqual(sample['trueWindSpeedKn'], 9.72, places=2)
        self.assertTrue(sample['trueWindDirectionDeg'] < 1 or sample['trueWindDirectionDeg'] > 359)

    def test_boat_relative_needs_true_heading(self):
        d = WindDecoder()
        d.feed(frame(130306, wind(5, 165, 4)))
        self.assertIsNone(d.sample('2026-12-01T12:00:00Z'))
        # Heading magnetic 292 degrees plus 2 degrees east variation.
        heading = bytes([255]) + round(math.radians(292)/.0001).to_bytes(2,'little') + bytes.fromhex('ff 7f') + round(math.radians(2)/.0001).to_bytes(2,'little',signed=True) + bytes([253])
        d.feed(frame(127250, heading))
        self.assertAlmostEqual(d.sample('2026-12-01T12:00:00Z')['trueWindDirectionDeg'], 99, delta=.02)

    def test_apparent_and_unavailable_not_published(self):
        d=WindDecoder()
        d.feed(frame(130306, wind(5, 90, 2)))
        d.feed(frame(130306, bytes.fromhex('ff ff ff ff ff f8 ff ff')))
        self.assertIsNone(d.sample('2026-12-01T12:00:00Z'))

    def test_truncated_frame_ignored(self):
        d=WindDecoder()
        for line in ['broken', frame(130306,b'\x00')]:d.feed(line)
        self.assertIsNone(d.sample('2026-12-01T12:00:00Z'))
