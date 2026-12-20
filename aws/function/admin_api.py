"""Private boat admin: sail plans per trip (public read) and the maintenance log (private).

Writes use the same private capability as the alarm control page
(alarm.html#<capability>), so one secret link manages the boat.
"""
import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

s3 = boto3.client("s3")

CAPABILITY_LABEL = b"kisero-alarm-control-v1"
TRIP_ID = re.compile(r"^[A-Za-z0-9_]{1,64}$")
TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ENTRY_ID = re.compile(r"^[a-f0-9]{32}$")
MAIN = {"full", "reef1", "reef2", "down"}
JIB = {"none", "100", "80", "60", "40"}
KITE = {"none", "A1.5", "A2"}
CATEGORIES = {"engine", "rigging", "sails", "hull", "electrical", "plumbing", "safety", "electronics", "other"}
MAX_CHANGES = 500
MAX_ENTRIES = 2000
MAINTENANCE_KEY = "admin/maintenance.json"


def reply(status, body):
    return {"statusCode": status, "headers": {
        "content-type": "application/json", "cache-control": "no-store",
        "access-control-allow-origin": os.environ["WEB_ORIGIN"]},
        "body": json.dumps(body)}


def capability_ok(headers, get_token):
    expected = hmac.new(get_token().encode(), CAPABILITY_LABEL, hashlib.sha256).hexdigest()
    return hmac.compare_digest(headers.get("authorization", ""), "Bearer " + expected)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def valid_time(value):
    if not isinstance(value, str) or not TIME.match(value):
        return False
    try:
        return datetime.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def valid_date(value):
    if not isinstance(value, str) or not DATE.match(value):
        return False
    try:
        return datetime.fromisoformat(value).date().isoformat() == value
    except ValueError:
        return False


def short_text(value, limit, required=False):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError("invalid text")
    return value.strip()


def number(value, low, high):
    if value is None or value == "":
        return None
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError("invalid number")
    return value


def normalize_plan(plan, trip_id):
    """Mirror of KiseroSailPlan.normalize in the website, so both sides agree."""
    if not isinstance(plan, dict) or plan.get("tripId") != trip_id or not isinstance(plan.get("changes"), list):
        raise ValueError("invalid sail plan")
    if len(plan["changes"]) > MAX_CHANGES:
        raise ValueError("too many sail changes")
    changes = {}
    for change in plan["changes"]:
        if (not isinstance(change, dict) or not valid_time(change.get("time")) or change.get("main") not in MAIN
                or change.get("jib") not in JIB or not isinstance(change.get("staysail"), bool)
                or change.get("kite") not in KITE or not isinstance(change.get("note", ""), str)
                or len(change.get("note", "")) > 1000):
            raise ValueError("invalid sail change")
        changes[change["time"]] = {name: change.get(name, "") for name in ("time", "main", "jib", "staysail", "kite", "note")}
    result = {"tripId": trip_id}
    if plan.get("example") is True:
        result["example"] = True
    result["changes"] = [changes[t] for t in sorted(changes)]
    return result


def normalize_entry(entry):
    if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not ENTRY_ID.match(entry["id"]):
        raise ValueError("invalid entry id")
    if not valid_date(entry.get("date")):
        raise ValueError("invalid date")
    if entry.get("category") not in CATEGORIES:
        raise ValueError("invalid category")
    result = {"id": entry["id"], "date": entry["date"], "category": entry["category"],
              "title": short_text(entry.get("title"), 120, required=True),
              "notes": short_text(entry.get("notes", ""), 4000)}
    for name, high in (("engineHours", 100000), ("costEur", 1000000)):
        value = number(entry.get(name), 0, high)
        if value is not None:
            result[name] = value
    due = entry.get("nextDue") or None
    if due is not None:
        if not valid_date(due):
            raise ValueError("invalid next due date")
        result["nextDue"] = due
    return result


def read_json(bucket, key):
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return None, None
        raise
    return json.loads(obj["Body"].read()), obj["ETag"]


def write_json(bucket, key, body, etag):
    condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
    s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(body, separators=(",", ":")).encode(),
                  ContentType="application/json", ServerSideEncryption="AES256", **condition)


def update_maintenance(bucket, change):
    """Apply one upsert/delete under a conditional write; concurrent edits retry, never overwrite."""
    for attempt in range(5):
        log, etag = read_json(bucket, MAINTENANCE_KEY)
        log = log or {"schemaVersion": 1, "entries": []}
        entries = {row["id"]: row for row in log["entries"]}
        change(entries)
        if len(entries) > MAX_ENTRIES:
            raise ValueError("maintenance log is full")
        log["entries"] = sorted(entries.values(), key=lambda row: (row["date"], row["id"]), reverse=True)
        log["updatedAt"] = now()
        try:
            write_json(bucket, MAINTENANCE_KEY, log, etag)
            return log
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] not in (409, 412):
                raise
            time.sleep(0.05 * (attempt + 1))
    return None


def flag_trip(bucket, trip_id, has_plan):
    """Mark the trip in the public index so the home page can pick the right view
    without one request per trip. Best effort: the plan itself is already saved."""
    key = "published/index.json"
    for attempt in range(5):
        index, etag = read_json(bucket, key)
        if not index:
            return False
        for trip in index.get("trips", []):
            if trip.get("id") == trip_id:
                if trip.get("sailPlan") is has_plan:
                    return True
                trip["sailPlan"] = has_plan
                break
        else:
            return False
        try:
            write_json(bucket, key, index, etag)
            return True
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] not in (409, 412):
                raise
            time.sleep(0.05 * (attempt + 1))
    return False


def http(event, get_token):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    bucket = os.environ["BUCKET"]

    if path.startswith("/v1/sail-plans/"):
        trip_id = path[len("/v1/sail-plans/"):]
        if not TRIP_ID.match(trip_id):
            return reply(400, {"error": "invalid trip id"})
        key = f"published/sail-plans/{trip_id}.json"
        if method == "GET":
            plan, _ = read_json(bucket, key)
            return reply(200, plan) if plan else reply(404, {"error": "not found"})
        if method != "POST":
            return reply(404, {"error": "not found"})
        if not capability_ok(headers, get_token):
            return reply(401, {"error": "private admin link required"})
        if len(event.get("body") or "") > 200_000:
            return reply(413, {"error": "sail plan too large"})
        try:
            s3.head_object(Bucket=bucket, Key=f"published/trips/{trip_id}.json")
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] in (403, 404):
                return reply(404, {"error": "unknown trip"})
            raise
        try:
            plan = normalize_plan(json.loads(event.get("body") or "{}"), trip_id)
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            return reply(400, {"error": str(error) or "invalid sail plan"})
        plan["updatedAt"] = now()
        s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(plan, separators=(",", ":")).encode(),
                      ContentType="application/json", ServerSideEncryption="AES256")
        flag_trip(bucket, trip_id, bool(plan["changes"]) and not plan.get("example"))
        return reply(200, plan)

    if not capability_ok(headers, get_token):
        return reply(401, {"error": "private admin link required"})
    if path == "/v1/admin/session" and method == "GET":
        return reply(200, {"ok": True})
    if path == "/v1/maintenance" and method == "GET":
        log, _ = read_json(bucket, MAINTENANCE_KEY)
        return reply(200, log or {"schemaVersion": 1, "entries": []})
    if path == "/v1/maintenance" and method == "POST":
        if len(event.get("body") or "") > 20_000:
            return reply(413, {"error": "entry too large"})
        try:
            payload = json.loads(event.get("body") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("object required")
            if payload.get("action") == "upsert":
                entry = normalize_entry(payload.get("entry"))
                change = lambda entries: entries.__setitem__(entry["id"], entry)
            elif payload.get("action") == "delete":
                entry_id = payload.get("id")
                if not isinstance(entry_id, str) or not ENTRY_ID.match(entry_id):
                    raise ValueError("invalid entry id")
                change = lambda entries: entries.pop(entry_id, None)
            else:
                raise ValueError("action must be upsert or delete")
            log = update_maintenance(bucket, change)
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            return reply(400, {"error": str(error) or "invalid request"})
        if log is None:
            return reply(503, {"error": "maintenance log busy; retry"})
        return reply(200, log)
    return reply(404, {"error": "not found"})
