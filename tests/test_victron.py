import importlib.util
import unittest
from collector.victron_collector import CHARGER_RECORD, SOLAR_RECORD, build_sample, configured_devices, decode, decrypt

KEY = bytes(range(16))  # Synthetic; never commit a real device key.


def record(record_type, fields, key=KEY, counter=0x0173):
    """Build an encrypted broadcast from (value, bit width) fields."""
    bits = offset = 0
    for value, size in fields:
        bits |= (value & (1 << size) - 1) << offset
        offset += size
    plain = bits.to_bytes((offset + 7) // 8, "little")
    head = bytes([0x10, 2, 0x54, 0xA0, record_type]) + counter.to_bytes(2, "little") + key[:1]
    return head + decrypt(head + plain, key)  # CTR mode: the same operation both ways.


def solar(volts=1342, amps=4, power=6):
    return record(SOLAR_RECORD, [(3, 8), (0, 8), (volts, 16), (amps, 16), (12, 16), (power, 16), (0x1FF, 9), (0, 7)])


def charger():
    return record(CHARGER_RECORD, [(4, 8), (0, 8), (1344, 13), (10, 11)] + [(0x1FFF, 13), (0x7FF, 11)] * 2 + [(127, 7), (511, 9)])


@unittest.skipUnless(importlib.util.find_spec("cryptography"), "needs python3-cryptography")
class VictronTests(unittest.TestCase):
    def test_solar(self):
        self.assertEqual(decode(solar(), KEY, SOLAR_RECORD), {
            "solarBatteryV": 13.42, "solarCurrentA": .4, "solarYieldTodayWh": 120,
            "solarPowerW": 6, "solarState": "bulk", "solarError": 0})

    def test_negative_current_and_unavailable_values(self):
        row = decode(solar(volts=0x7FFF, amps=-5, power=0xFFFF), KEY, SOLAR_RECORD)
        self.assertEqual(row["solarCurrentA"], -.5)
        self.assertNotIn("solarBatteryV", row)
        self.assertNotIn("solarPowerW", row)

    def test_shore_charger(self):
        self.assertEqual(decode(charger(), KEY, CHARGER_RECORD), {
            "shoreBatteryV": 13.44, "shoreCurrentA": 1.0, "shoreState": "absorption", "shoreError": 0})

    def test_wrong_key_and_unusable_records(self):
        with self.assertRaises(ValueError):
            decode(solar(), b"\x01" + KEY[1:], SOLAR_RECORD)
        self.assertIsNone(decode(bytes.fromhex("100039a3"), KEY, CHARGER_RECORD))
        self.assertIsNone(decode(solar(), KEY, CHARGER_RECORD))
        self.assertIsNone(decode(solar()[:12], KEY, SOLAR_RECORD))

    def test_missing_device_is_left_out(self):
        devices = {"A": ("SOLAR", KEY, SOLAR_RECORD), "B": ("CHARGER", KEY, CHARGER_RECORD)}
        sample = build_sample(devices, {"A": solar()}, "2026-12-20T10:00:00Z")
        self.assertEqual(sample["kind"], "power")
        self.assertFalse([name for name in sample if name.startswith("shore")])
        self.assertIsNone(build_sample(devices, {}, "2026-12-20T10:00:00Z"))


class ConfigurationTests(unittest.TestCase):
    def test_mac_formats_and_errors(self):
        env = {"KISERO_VICTRON_SOLAR_MAC": "aabbccddeeff", "KISERO_VICTRON_SOLAR_KEY": KEY.hex()}
        self.assertEqual(list(configured_devices(env)), ["AA:BB:CC:DD:EE:FF"])
        for bad in ({}, {**env, "KISERO_VICTRON_SOLAR_KEY": "12"}, {**env, "KISERO_VICTRON_SOLAR_MAC": ""}):
            with self.assertRaises(RuntimeError):
                configured_devices(bad)


if __name__ == "__main__":
    unittest.main()
