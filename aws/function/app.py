"""API handler: private immutable raw uploads, public exact-track JSON reads."""
import hashlib
import hmac
import json
import math
import os
import time
import admin_api
import alarm_api
import home_snapshot
from datetime import datetime, timedelta, timezone
import boto3
from botocore.exceptions import ClientError

s3 = boto3.client("s3")
ssm = boto3.client("ssm")


def response(status, body, origin):
    return {"statusCode": status, "headers": {"content-type": "application/json",
            "access-control-allow-origin": origin, "cache-control": "public, max-age=60"},
            "body": json.dumps(body)}


_cached_token = None
_token_until = 0

def get_token():
    global _cached_token, _token_until
    if time.monotonic() >= _token_until:
        _cached_token = ssm.get_parameter(Name=os.environ["TOKEN_PARAMETER"], WithDecryption=True)["Parameter"]["Value"]
        _token_until = time.monotonic() + 300
    return _cached_token

def authorized(headers):
    normalized = {key.lower(): value for key, value in headers.items()}
    token = normalized.get("authorization", "")
    expected = get_token()
    return token.startswith("Bearer ") and hmac.compare_digest(token[7:], expected)


def normalize_sensor_sample(payload):
    if payload.get("kind") == "wind":
        return normalize_wind_sample(payload)
    if payload.get("kind") == "power":
        return normalize_power_sample(payload)
    observed_at = payload.get("observedAt")
    temperature = payload.get("temperatureC")
    humidity = payload.get("humidityPct")
    if not isinstance(observed_at, str) or not isinstance(temperature, (int, float)) or isinstance(temperature, bool) or not isinstance(humidity, (int, float)) or isinstance(humidity, bool):
        return None
    try:
        parsed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    parsed = parsed.astimezone(timezone.utc).replace(microsecond=0)
    temperature = float(temperature)
    humidity = float(humidity)
    if not math.isfinite(temperature) or not math.isfinite(humidity) or not (-40 <= temperature <= 125) or not (0 <= humidity <= 100):
        return None
    return {"observedAt": parsed.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "temperatureC": round(temperature, 2), "humidityPct": round(humidity, 1)}


def normalize_wind_sample(payload):
    try:
        stamp = datetime.fromisoformat(payload["observedAt"].replace("Z", "+00:00"))
        speed, direction = payload["trueWindSpeedKn"], payload["trueWindDirectionDeg"]
        if stamp.tzinfo is None or any(type(v) not in (int, float) or not math.isfinite(v) for v in (speed, direction)):
            return None
        if not (0 <= speed <= 250 and 0 <= direction < 360):
            return None
        if stamp > datetime.now(timezone.utc) + timedelta(minutes=5):
            return None
        return {"kind": "wind", "observedAt": stamp.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "trueWindSpeedKn": round(speed, 2), "trueWindDirectionDeg": round(direction, 2) % 360}
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def normalize_power_sample(payload):
    """Accept readings from the solar charger, the shore charger, or both."""
    limits = {"solarBatteryV": (-328, 328), "solarCurrentA": (-3277, 3277), "solarYieldTodayWh": (0, 655350),
              "solarPowerW": (0, 65535), "solarError": (0, 255),
              "shoreBatteryV": (0, 82), "shoreCurrentA": (0, 205), "shoreError": (0, 255)}
    try:
        stamp = datetime.fromisoformat(payload["observedAt"].replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp > datetime.now(timezone.utc) + timedelta(minutes=5):
            return None
        readings = {}
        for name, (low, high) in limits.items():
            if name in payload:
                value = payload[name]
                if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
                    return None
                readings[name] = round(value, 2)
        if not readings:
            return None
        for name in ("solarState", "shoreState"):
            if name in payload:
                state = payload[name]
                if not isinstance(state, str) or not 0 < len(state) <= 24 or not state.replace("-", "").isalnum():
                    return None
                readings[name] = state
        return {"kind": "power", "observedAt": stamp.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                **readings}
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


TRIP_FIELDS = ("id", "start", "end", "pointCount", "distanceNm", "averageSogKn", "maxSogKn")
READING_FIELDS = {"TWS", "AWS", "TWA", "AWA", "TWD", "Depth", "Heading", "Rudder", "STW", "WaterTemperature"}


def update_trip_index(bucket, summaries):
    """Merge summaries using a conditional write so concurrent arrivals cannot lose trips."""
    key = "published/index.json"
    for attempt in range(5):
        try:
            obj = s3.get_object(Bucket=bucket, Key=key)
            index = json.loads(obj["Body"].read())
            condition = {"IfMatch": obj["ETag"]}
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            index = {"schemaVersion": 1, "trips": []}
            condition = {"IfNoneMatch": "*"}
        trips = {trip["id"]: trip for trip in index["trips"]}
        for trip in summaries:
            # Keep the sail-plan flag that admin_api sets; re-uploads only refresh the summary.
            flag = trips.get(trip["id"], {}).get("sailPlan")
            trips[trip["id"]] = {**trip, **({"sailPlan": flag} if flag is not None else {})}
        index["trips"] = sorted(trips.values(), key=lambda trip: (trip["start"], trip["id"]), reverse=True)
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(index).encode(),
                          ContentType="application/json", ServerSideEncryption="AES256", **condition)
            return True
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] not in (409, 412):
                raise
            time.sleep(0.05 * (attempt + 1))
    return False


def update_sensor_history(bucket, sample):
    # Power has its own file so the cabin and wind charts do not download it.
    key = "published/sensors/power.json" if sample.get("kind") == "power" else "published/sensors/history.json"
    for attempt in range(5):
        try:
            history_object = s3.get_object(Bucket=bucket, Key=key)
            history = json.loads(history_object["Body"].read())
            condition = {"IfMatch": history_object["ETag"]}
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            history = {"schemaVersion": 1, "samples": []}
            condition = {"IfNoneMatch": "*"}
        field = "windSamples" if sample.get("kind") == "wind" else "samples"
        samples = {row["observedAt"]: row for row in history.get(field, [])}
        samples[sample["observedAt"]] = sample
        clock = datetime.now(timezone.utc)
        cutoff = (clock - timedelta(days=31)).isoformat(timespec="seconds").replace("+00:00", "Z")
        history[field] = [samples[stamp] for stamp in sorted(samples) if stamp >= cutoff]
        history["updatedAt"] = clock.isoformat(timespec="seconds").replace("+00:00", "Z")
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(history, separators=(",", ":")).encode(),
                          ContentType="application/json", ServerSideEncryption="AES256", **condition)
            return True
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] not in (409, 412):
                raise
            time.sleep(0.05 * (attempt + 1))
    return False


def handler(event, context):
    if "connectionId" in event.get("requestContext", {}):
        return alarm_api.websocket(event, context)
    if event.get("rawPath", "").startswith("/v1/alarm") or event.get("rawPath") == "/v1/motion":
        return alarm_api.http(event, context, authorized, get_token)
    if event.get("rawPath", "").startswith(("/v1/sail-plans/", "/v1/maintenance", "/v1/admin/")):
        return admin_api.http(event, get_token)
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "")
    origin = os.environ["WEB_ORIGIN"]
    bucket = os.environ["BUCKET"]
    if method == "POST" and path == "/v1/ingest":
        if not authorized(event.get("headers", {})):
            return response(401, {"error": "unauthorized"}, origin)
        payload = json.loads(event.get("body") or "{}")
        raw = payload.get("rawCsvBase64")
        derived = payload.get("trips", [])
        if not raw or not isinstance(derived, list):
            return response(400, {"error": "rawCsvBase64 and trips are required"}, origin)
        import base64
        raw_bytes = base64.b64decode(raw, validate=True)
        if not raw_bytes or len(raw_bytes) > 5 * 1024 * 1024:
            return response(413, {"error": "CSV export is empty or too large"}, origin)
        digest = hashlib.sha256(raw_bytes).hexdigest()
        try:
            s3.put_object(Bucket=bucket, Key=f"raw/{digest}.csv", Body=raw_bytes,
                          ContentType="text/csv", ServerSideEncryption="AES256", IfNoneMatch="*")
        except ClientError as error:
            if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                raise
        safe_trips = []
        if len(derived) > 100:
            return response(400, {"error": "too many trips"}, origin)
        for trip in derived:
            trip_id = trip.get("id", "") if isinstance(trip, dict) else ""
            if not isinstance(trip_id, str) or not trip_id.replace("T", "").replace("Z", "").replace("_", "").isalnum():
                return response(400, {"error": "invalid trip id"}, origin)
            track = trip.get("track")
            if not isinstance(track, list) or not track or len(track) > 20000:
                return response(400, {"error": "invalid track"}, origin)
            for point in track:
                if (not isinstance(point, list) or len(point) != 4 or
                    not all(type(value) in (int, float) and math.isfinite(value) for value in point[:2] + point[3:]) or
                    not (-180 <= point[0] <= 180 and -90 <= point[1] <= 90) or
                    not isinstance(point[2], str)):
                    return response(400, {"error": "invalid track point"}, origin)
            if not all(key in trip for key in TRIP_FIELDS) or not all(isinstance(trip[key], str) for key in ("start", "end")):
                return response(400, {"error": "trip summary is incomplete"}, origin)
            safe_trip = {key: trip[key] for key in TRIP_FIELDS}
            safe_trip["track"] = track
            if "readings" in trip:
                readings = trip["readings"]
                times = {point[2] for point in track}
                if not isinstance(readings, dict) or not readings.keys() <= times:
                    return response(400, {"error": "invalid readings timestamps"}, origin)
                for row in readings.values():
                    if not isinstance(row, dict) or not row.keys() <= READING_FIELDS or not all(
                        type(value) in (int, float) and math.isfinite(value) for value in row.values()
                    ):
                        return response(400, {"error": "invalid readings"}, origin)
                if readings:
                    safe_trip["readings"] = readings
            safe_trips.append(safe_trip)
        for trip in safe_trips:
            s3.put_object(Bucket=bucket, Key=f"published/trips/{trip['id']}.json",
                          Body=json.dumps(trip, separators=(",", ":")).encode(),
                          ContentType="application/json", ServerSideEncryption="AES256")
        summaries = [{key: trip[key] for key in TRIP_FIELDS} for trip in safe_trips]
        if summaries and not update_trip_index(bucket, summaries):
            return response(503, {"error": "trip index busy; retry upload"}, origin)
        return response(200, {"accepted": True, "sha256": digest}, origin)
    if method == "POST" and path == "/v1/sensors":
        if not authorized(event.get("headers", {})):
            return response(401, {"error": "unauthorized"}, origin)
        try:
            payload = json.loads(event.get("body") or "{}")
        except (TypeError, json.JSONDecodeError):
            return response(400, {"error": "invalid JSON"}, origin)
        if not isinstance(payload, dict):
            return response(400, {"error": "sensor sample must be a JSON object"}, origin)
        sample = normalize_sensor_sample(payload)
        if sample is None:
            return response(400, {"error": "invalid sensor sample"}, origin)
        raw_bytes = json.dumps(sample, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(raw_bytes).hexdigest()
        date_path = sample["observedAt"][:10].replace("-", "/")
        try:
            s3.put_object(Bucket=bucket, Key=f"raw/sensors/{date_path}/{digest}.json", Body=raw_bytes,
                          ContentType="application/json", ServerSideEncryption="AES256", IfNoneMatch="*")
        except ClientError as error:
            if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                raise
        if not update_sensor_history(bucket, sample):
            return response(503, {"error": "sensor history busy; retry upload"}, origin)
        if "kind" not in sample:
            home_snapshot.record(alarm_api.table(), "cabin", sample)
        return response(200, {"accepted": True, "observedAt": sample["observedAt"]}, origin)
    if method == "GET" and path == "/v1/home":
        saved = alarm_api.table().get_item(Key=home_snapshot.KEY).get("Item", {})
        try:
            archive = s3.get_object(Bucket=bucket, Key="published/index.json")
            trips = json.loads(archive["Body"].read())["trips"]
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            trips = []
        body = alarm_api.plain({name: saved[name] for name in home_snapshot.FIELDS if name in saved})
        result = response(200, {"schemaVersion": 1, "trips": trips, **body}, origin)
        result["headers"]["cache-control"] = "public, max-age=10, stale-if-error=86400"
        return result
    if method == "GET" and path == "/v1/trips":
        try:
            obj = s3.get_object(Bucket=bucket, Key="published/index.json")
        except ClientError as error:
            if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                return response(200, {"schemaVersion": 1, "trips": []}, origin)
            raise
        return response(200, json.loads(obj["Body"].read()), origin)
    if method == "GET" and path in ("/v1/sensors", "/v1/power"):
        name = "power" if path == "/v1/power" else "history"
        try:
            obj = s3.get_object(Bucket=bucket, Key=f"published/sensors/{name}.json")
        except ClientError as error:
            if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                return response(200, {"schemaVersion": 1, "samples": []}, origin)
            raise
        return response(200, json.loads(obj["Body"].read()), origin)
    prefix = "/v1/trips/"
    if method == "GET" and path.startswith(prefix):
        trip_id = path[len(prefix):]
        if not trip_id.replace("T", "").replace("Z", "").replace("_", "").isalnum():
            return response(400, {"error": "invalid trip id"}, origin)
        try:
            obj = s3.get_object(Bucket=bucket, Key=f"published/trips/{trip_id}.json")
        except ClientError as error:
            if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                return response(404, {"error": "not found"}, origin)
            raise
        return response(200, json.loads(obj["Body"].read()), origin)
    return response(404, {"error": "not found"}, origin)
