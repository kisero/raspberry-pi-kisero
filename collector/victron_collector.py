#!/usr/bin/env python3
"""Receive Victron Instant Readout broadcasts; never pair with or connect to a device."""
import asyncio
import json
import os
import sqlite3
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

VICTRON_COMPANY_ID = 0x02E1
SOLAR_RECORD, CHARGER_RECORD = 0x01, 0x08
# Output keys are prefixed "solar" and "shore".
DEVICES = {"SOLAR": SOLAR_RECORD, "CHARGER": CHARGER_RECORD}
STATES = {0: "off", 1: "low-power", 2: "fault", 3: "bulk", 4: "absorption", 5: "float",
          6: "storage", 7: "equalize", 11: "power-supply", 245: "starting",
          246: "repeated-absorption", 247: "recondition", 248: "battery-safe",
          252: "external-control"}


def decrypt(data, key):
    """Decrypt one Instant Readout record (AES-128-CTR, little-endian counter)."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    body = data[8:]
    if len(body) > 16:
        raise ValueError("unexpected record length")
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    stream = encryptor.update(data[5:7] + bytes(14)) + encryptor.finalize()
    return bytes(a ^ b for a, b in zip(body, stream))


def decode(data, key, record_type):
    """Return readings from manufacturer data, or None if it is not a usable record."""
    if len(data) < 9 or data[0] != 0x10 or data[4] != record_type:
        return None  # Includes the short name-only broadcast sent with Instant Readout off.
    if data[7] != key[0]:
        raise ValueError("key does not match this device; it changes when the Bluetooth PIN changes")
    plain = decrypt(data, key)
    bits, offset = int.from_bytes(plain, "little"), 0

    def take(size, signed=False):
        """Read the next field, mapping Victron's not-available value to None."""
        nonlocal offset
        value = bits >> offset & (1 << size) - 1
        offset += size
        if value == (1 << size - (1 if signed else 0)) - 1:
            return None
        return value - (1 << size) if signed and value >> size - 1 else value

    def scaled(value, factor, digits):
        return None if value is None else round(value * factor, digits)

    if len(plain) < (12 if record_type == SOLAR_RECORD else 13):
        return None
    state, error = take(8), take(8)
    if record_type == SOLAR_RECORD:
        row = {"solarBatteryV": scaled(take(16, True), .01, 2),
               "solarCurrentA": scaled(take(16, True), .1, 1),
               "solarYieldTodayWh": scaled(take(16), 10, 0),
               "solarPowerW": take(16)}
        prefix = "solar"
    else:
        row = {"shoreBatteryV": scaled(take(13), .01, 2),
               "shoreCurrentA": scaled(take(11), .1, 1)}
        prefix = "shore"
    row[prefix + "State"] = None if state is None else STATES.get(state, "state-%d" % state)
    row[prefix + "Error"] = error
    return {name: value for name, value in row.items() if value is not None} or None


def configured_devices(env):
    devices = {}
    for name, record_type in DEVICES.items():
        mac = env.get("KISERO_VICTRON_%s_MAC" % name, "").strip()
        key = env.get("KISERO_VICTRON_%s_KEY" % name, "").strip()
        if not mac and not key:
            continue
        mac = mac.replace(":", "").upper()
        try:
            valid = len(bytes.fromhex(mac)) == 6 and len(bytes.fromhex(key)) == 16
        except ValueError:
            valid = False
        if not valid:
            raise RuntimeError("KISERO_VICTRON_%s_MAC or _KEY is not valid" % name)
        devices[":".join(mac[i:i + 2] for i in range(0, 12, 2))] = (name, bytes.fromhex(key), record_type)
    if not devices:
        raise RuntimeError("no Victron device is configured")
    return devices


async def listen(addresses, duration):
    """Return the newest Instant Readout broadcast heard from each configured address."""
    from bleak import BleakScanner
    latest = {}

    def heard(device, advertisement):
        data = advertisement.manufacturer_data.get(VICTRON_COMPANY_ID)
        address = device.address.upper()
        if data and address in addresses and data[0] == 0x10:
            latest[address] = bytes(data)

    async with BleakScanner(heard):
        await asyncio.sleep(duration)
    return latest


def build_sample(devices, latest, observed_at):
    readings = {}
    for address, (name, key, record_type) in devices.items():
        try:
            row = decode(latest[address], key, record_type) if address in latest else None
        except ValueError as error:
            print("%s: %s" % (name, error), flush=True)
            continue
        if row:
            readings.update(row)
        else:
            print("%s: no Instant Readout data heard" % name, flush=True)
    return {"kind": "power", "observedAt": observed_at, **readings} if readings else None


def collect():
    devices = configured_devices(os.environ)
    latest = asyncio.run(listen(devices, float(os.environ.get("KISERO_VICTRON_LISTEN_SECONDS", "15"))))
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return build_sample(devices, latest, stamp)


def upload(db):
    for stamp, payload in db.execute("SELECT observed_at, payload FROM samples ORDER BY observed_at").fetchall():
        request = urllib.request.Request(
            os.environ["KISERO_API_URL"].rstrip("/") + "/v1/sensors", data=payload.encode(), method="POST",
            headers={"Authorization": "Bearer " + os.environ["KISERO_DEVICE_TOKEN"],
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=20) as result:
            accepted = json.load(result)
        if not accepted.get("accepted") or accepted.get("observedAt") != stamp:
            raise RuntimeError("Power upload was not acknowledged")
        db.execute("DELETE FROM samples WHERE observed_at = ?", (stamp,))
        db.commit()
        print("Uploaded power sample " + stamp, flush=True)


def main():
    if sys.argv[1:] == ["--check"]:  # Read once; do not queue or upload.
        print(json.dumps(collect()), flush=True)
        return
    if sys.argv[1:]:
        raise SystemExit("usage: victron_collector.py [--check]")
    path = Path(os.environ.get("KISERO_VICTRON_QUEUE", "/var/lib/kisero/victron.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with sqlite3.connect(path) as db:
        os.chmod(path, 0o600)
        db.execute("CREATE TABLE IF NOT EXISTS samples (observed_at TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        try:
            sample = collect()
        except Exception as error:  # Bluetooth trouble must not block queued uploads.
            print("Victron readings unavailable: %s" % error, flush=True)
            sample = None
        if sample:
            db.execute("INSERT OR IGNORE INTO samples VALUES (?, ?)", (sample["observedAt"], json.dumps(sample)))
            db.commit()
            print(json.dumps(sample), flush=True)
        upload(db)


if __name__ == "__main__":
    main()
