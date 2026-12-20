"""Exercise power validation and storage without AWS credentials."""
import ast
import io
import json
import math
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

source = ast.parse((Path(__file__).resolve().parents[1] / "aws/function/app.py").read_text())
names = ("normalize_sensor_sample", "normalize_wind_sample", "normalize_power_sample", "update_sensor_history")
module = ast.Module(body=[node for node in source.body if isinstance(node, ast.FunctionDef) and node.name in names], type_ignores=[])
ns = {"datetime": datetime, "timedelta": timedelta, "timezone": timezone, "math": math, "json": json}
exec(compile(module, "app.py", "exec"), ns)


class PowerApiTests(unittest.TestCase):
    sample = {"kind": "power", "observedAt": "2026-12-20T10:00:00Z", "solarPowerW": 6,
              "solarBatteryV": 13.42, "solarState": "bulk"}

    def test_validation(self):
        normalize = ns["normalize_sensor_sample"]
        self.assertEqual(normalize(self.sample), self.sample)
        self.assertNotIn("extra", normalize({**self.sample, "extra": "x"}))
        for name, value in [("solarPowerW", True), ("solarPowerW", float("nan")), ("solarBatteryV", 1000),
                            ("solarState", "<script>"), ("observedAt", "tomorrow"), ("observedAt", "2099-01-01T00:00:00Z")]:
            self.assertIsNone(normalize({**self.sample, name: value}), name)
        self.assertIsNone(normalize({"kind": "power", "observedAt": "2026-12-20T10:00:00Z", "solarState": "off"}))

    def test_power_is_stored_apart_from_cabin_and_wind(self):
        files = {"published/sensors/history.json": {"schemaVersion": 1, "samples": [], "windSamples": []},
                 "published/sensors/power.json": {"schemaVersion": 1, "samples": []}}

        class Store:
            def get_object(self, Key, **kwargs):
                return {"Body": io.BytesIO(json.dumps(files[Key]).encode()), "ETag": "existing"}

            def put_object(self, Key, Body, **kwargs):
                files[Key] = json.loads(Body)

        ns["s3"] = Store()
        before = dict(files["published/sensors/history.json"])
        sample = {**self.sample, "observedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
        self.assertTrue(ns["update_sensor_history"]("test", sample))
        self.assertEqual(files["published/sensors/power.json"]["samples"], [sample])
        self.assertEqual(files["published/sensors/history.json"], before)


if __name__ == "__main__":
    unittest.main()
