"""Exercise API validation and shared history without AWS credentials."""
import ast
import io
import json
import math
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

source=ast.parse((Path(__file__).resolve().parents[1]/'aws/function/app.py').read_text())
module=ast.Module(body=[node for node in source.body if isinstance(node,ast.FunctionDef) and node.name in ('normalize_sensor_sample','normalize_wind_sample','update_sensor_history')],type_ignores=[])
ns={'datetime':datetime,'timedelta':timedelta,'timezone':timezone,'math':math,'json':json}
exec(compile(module,'app.py','exec'),ns)


class WindApiTests(unittest.TestCase):
    def test_validation(self):
        sample={'kind':'wind','observedAt':'2026-12-01T12:00:00Z','trueWindSpeedKn':12.5,'trueWindDirectionDeg':359.999}
        self.assertEqual(ns['normalize_sensor_sample'](sample)['trueWindDirectionDeg'],0)
        for key,value in [('trueWindSpeedKn',True),('trueWindDirectionDeg',360),('trueWindSpeedKn',float('nan')),('observedAt','tomorrow')]:
            self.assertIsNone(ns['normalize_sensor_sample']({**sample,key:value}))

    def test_wind_cannot_overwrite_cabin_at_same_time(self):
        stamp=datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z')
        cabin={'observedAt':stamp,'temperatureC':20,'humidityPct':70}
        wind={'observedAt':stamp,'kind':'wind','trueWindSpeedKn':12,'trueWindDirectionDeg':80}
        class Store:
            data={'samples':[cabin]}
            def get_object(self,**kwargs):return {'Body':io.BytesIO(json.dumps(self.data).encode()),'ETag':'existing'}
            def put_object(self,**kwargs):self.data=json.loads(kwargs['Body'])
        store=Store();ns['s3']=store
        self.assertTrue(ns['update_sensor_history']('test',wind))
        self.assertEqual(store.data['samples'],[cabin]);self.assertEqual(store.data['windSamples'],[wind])
        self.assertTrue(ns['update_sensor_history']('test',cabin))
        self.assertEqual(store.data['windSamples'],[wind])
