"""Sail plan and maintenance admin API, with S3 replaced by an in-memory store."""
import hashlib
import hmac
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "aws/function"))
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-north-1")
try:
    import boto3  # noqa: F401
    from botocore.exceptions import ClientError
except ImportError:  # run without the AWS SDK installed, like the other tests
    import types

    class ClientError(Exception):
        def __init__(self, response, operation):
            super().__init__(operation)
            self.response = response

    sys.modules["boto3"] = types.SimpleNamespace(client=lambda *a, **k: None)
    sys.modules["botocore"] = types.ModuleType("botocore")
    sys.modules["botocore.exceptions"] = types.SimpleNamespace(ClientError=ClientError)
import admin_api  # noqa: E402

TOKEN = "device-secret"
CAP = hmac.new(TOKEN.encode(), b"kisero-alarm-control-v1", hashlib.sha256).hexdigest()


def error(status):
    return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "op")


class Store:
    def __init__(self):
        self.files = {"published/trips/GPS_20261202T133618.json": b"{}",
                      "published/index.json": json.dumps({"schemaVersion": 1, "trips": [
                          {"id": "GPS_20261202T133618", "start": "2026-12-02T13:36:18"}, {"id": "GPS_20261201T113315", "start": "2026-12-01T11:33:15"}]}).encode()}
        self.version = 0

    def get_object(self, Bucket, Key):
        if Key not in self.files:
            raise error(404)
        return {"Body": io.BytesIO(self.files[Key]), "ETag": f'"{hash(self.files[Key])}"'}

    def head_object(self, Bucket, Key):
        if Key not in self.files:
            raise error(404)

    def put_object(self, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **kwargs):
        if IfNoneMatch == "*" and Key in self.files:
            raise error(412)
        if IfMatch and (Key not in self.files or IfMatch != f'"{hash(self.files[Key])}"'):
            raise error(412)
        self.files[Key] = Body


def call(method, path, body=None, auth=True):
    event = {"requestContext": {"http": {"method": method}}, "rawPath": path,
             "headers": {"Authorization": "Bearer " + CAP} if auth else {},
             "body": json.dumps(body) if body is not None else None}
    result = admin_api.http(event, lambda: TOKEN)
    return result["statusCode"], json.loads(result["body"])


PLAN = {"tripId": "GPS_20261202T133618", "changes": [
    {"time": "2026-12-02T13:58:00", "main": "reef1", "jib": "80", "staysail": False, "kite": "none", "note": ""},
    {"time": "2026-12-02T13:36:30", "main": "full", "jib": "100", "staysail": False, "kite": "none", "note": "start"}]}


class AdminApiTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        patcher = mock.patch.object(admin_api, "s3", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"WEB_ORIGIN": "https://kisero.org", "BUCKET": "b"})
        env.start()
        self.addCleanup(env.stop)

    def test_sail_plan_round_trip_is_sorted_and_public_to_read(self):
        self.assertEqual(call("GET", "/v1/sail-plans/GPS_20261202T133618", auth=False)[0], 404)
        status, saved = call("POST", "/v1/sail-plans/GPS_20261202T133618", PLAN)
        self.assertEqual(status, 200)
        self.assertEqual([c["time"] for c in saved["changes"]], ["2026-12-02T13:36:30", "2026-12-02T13:58:00"])
        status, read = call("GET", "/v1/sail-plans/GPS_20261202T133618", auth=False)
        self.assertEqual((status, read["changes"]), (200, saved["changes"]))

    def test_saving_a_real_plan_flags_the_trip_in_the_index(self):
        index = lambda: {t["id"]: t.get("sailPlan") for t in json.loads(self.store.files["published/index.json"])["trips"]}
        call("POST", "/v1/sail-plans/GPS_20261202T133618", {**PLAN, "example": True})
        self.assertEqual(index(), {"GPS_20261202T133618": False, "GPS_20261201T113315": None})
        call("POST", "/v1/sail-plans/GPS_20261202T133618", PLAN)
        self.assertEqual(index()["GPS_20261202T133618"], True)
        call("POST", "/v1/sail-plans/GPS_20261202T133618", {**PLAN, "changes": []})
        self.assertEqual(index()["GPS_20261202T133618"], False)

    def test_trip_upload_keeps_the_sail_plan_flag(self):
        import ast, time
        source = ast.parse((Path(__file__).resolve().parents[1] / "aws/function/app.py").read_text())
        fn = [n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == "update_trip_index"]
        ns = {"json": json, "time": time, "ClientError": ClientError, "s3": self.store}
        exec(compile(ast.Module(body=fn, type_ignores=[]), "app.py", "exec"), ns)
        call("POST", "/v1/sail-plans/GPS_20261202T133618", PLAN)
        self.assertTrue(ns["update_trip_index"]("b", [{"id": "GPS_20261202T133618", "start": "2026-12-02T13:36:18", "end": "x"}]))
        trip = json.loads(self.store.files["published/index.json"])["trips"]
        self.assertEqual({t["id"]: t.get("sailPlan") for t in trip}["GPS_20261202T133618"], True)

    def test_sail_plan_write_needs_capability_valid_trip_and_values(self):
        self.assertEqual(call("POST", "/v1/sail-plans/GPS_20261202T133618", PLAN, auth=False)[0], 401)
        self.assertEqual(call("POST", "/v1/sail-plans/GPS_X", {**PLAN, "tripId": "GPS_X"})[0], 404)
        self.assertEqual(call("POST", "/v1/sail-plans/..%2F", PLAN)[0], 400)
        for bad in ({"main": "huge"}, {"time": "2026-02-30T10:00:00"}, {"staysail": "yes"}, {"note": "x" * 1001}):
            plan = {**PLAN, "changes": [{**PLAN["changes"][0], **bad}]}
            self.assertEqual(call("POST", "/v1/sail-plans/GPS_20261202T133618", plan)[0], 400, bad)
        self.assertEqual(call("POST", "/v1/sail-plans/GPS_20261202T133618", {**PLAN, "tripId": "other"})[0], 400)

    def test_maintenance_is_private_and_supports_upsert_and_delete(self):
        self.assertEqual(call("GET", "/v1/maintenance", auth=False)[0], 401)
        self.assertEqual(call("GET", "/v1/admin/session")[0], 200)
        entry = {"id": "a" * 32, "date": "2026-12-01", "category": "engine", "title": " Oil change ",
                 "notes": "Yanmar 2GM", "engineHours": 812.5, "costEur": 45, "nextDue": "2027-06-01"}
        status, log = call("POST", "/v1/maintenance", {"action": "upsert", "entry": entry})
        self.assertEqual(status, 200)
        self.assertEqual(log["entries"][0]["title"], "Oil change")
        later = {**entry, "id": "b" * 32, "date": "2026-12-15", "title": "Antifouling", "category": "hull"}
        later.pop("engineHours")
        call("POST", "/v1/maintenance", {"action": "upsert", "entry": later})
        status, log = call("GET", "/v1/maintenance")
        self.assertEqual([row["title"] for row in log["entries"]], ["Antifouling", "Oil change"])
        self.assertNotIn("engineHours", log["entries"][0])
        status, log = call("POST", "/v1/maintenance", {"action": "delete", "id": "a" * 32})
        self.assertEqual([row["id"] for row in log["entries"]], ["b" * 32])

    def test_maintenance_rejects_bad_entries(self):
        good = {"id": "c" * 32, "date": "2026-12-01", "category": "sails", "title": "Repair"}
        for bad in ({"id": "short"}, {"date": "yesterday"}, {"category": "party"}, {"title": "  "},
                    {"engineHours": -1}, {"costEur": True}, {"nextDue": "soon"}):
            self.assertEqual(call("POST", "/v1/maintenance", {"action": "upsert", "entry": {**good, **bad}})[0], 400, bad)
        self.assertEqual(call("POST", "/v1/maintenance", {"action": "wipe"})[0], 400)


if __name__ == "__main__":
    unittest.main()
