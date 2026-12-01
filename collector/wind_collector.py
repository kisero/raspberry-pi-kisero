#!/usr/bin/env python3
"""Receive existing Yacht Devices RAW output; never send gateway commands."""
import json
import math
import os
import socket
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


class WindDecoder:
    def __init__(self):
        self.winds = []
        self.headings = []
        self.variation = None

    def feed(self, line):
        try:
            parts = line.split()
            if len(parts) != 11 or parts[1] != 'R':
                return
            can_id = int(parts[2], 16)
            pgn = (can_id >> 8) & 0x1ffff
            if ((can_id >> 16) & 255) < 240:
                pgn &= ~255
            data = bytes.fromhex(' '.join(parts[3:]))
            unsigned = lambda a, b: int.from_bytes(data[a:b], 'little')
            signed = lambda a, b: int.from_bytes(data[a:b], 'little', signed=True)
            if pgn == 130306:
                speed, angle, ref = unsigned(1, 3), unsigned(3, 5), data[5] & 7
                if speed < 65533 and angle < 65533 and angle * .0001 <= math.tau and ref in (0, 1, 3, 4):
                    self.winds.append((speed * .01 * 1.94384449, math.degrees(angle * .0001), ref))
            elif pgn == 127250 and unsigned(1, 3) < 65533:
                ref = data[7] & 3
                variation = signed(5, 7)
                self.headings.append((math.degrees(unsigned(1, 3) * .0001), ref,
                                      math.degrees(variation * .0001) if abs(variation) < 32765 else None))
            elif pgn == 127258 and abs(signed(4, 6)) < 32765:
                self.variation = math.degrees(signed(4, 6) * .0001)
        except (ValueError, IndexError):
            return

    def sample(self, observed_at):
        heading = None
        for value, ref, variation in self.headings:
            if ref == 0:
                heading = value
                break
            if ref == 1 and (variation is not None or self.variation is not None):
                heading = value + (variation if variation is not None else self.variation)
        candidates = {}
        for speed, angle, ref in self.winds:
            direction = angle if ref == 0 else angle + self.variation if ref == 1 and self.variation is not None else angle + heading if ref in (3, 4) and heading is not None else None
            if direction is not None:
                candidates.setdefault(ref, []).append((speed, direction % 360))
        for ref in (0, 4, 3, 1):
            rows = candidates.get(ref)
            if not rows:
                continue
            sine = sum(math.sin(math.radians(row[1])) for row in rows)
            cosine = sum(math.cos(math.radians(row[1])) for row in rows)
            if math.hypot(sine, cosine) / len(rows) < .1:
                continue  # No meaningful mean direction.
            return {'kind': 'wind', 'observedAt': observed_at,
                    'trueWindSpeedKn': round(sum(row[0] for row in rows) / len(rows), 2),
                    'trueWindDirectionDeg': round(math.degrees(math.atan2(sine, cosine)) % 360, 2) % 360}
        return None


def collect():
    decoder = WindDecoder()
    host = os.environ.get('KISERO_YACHT_HOST', '10.42.0.149')
    port = int(os.environ.get('KISERO_YACHT_RAW_PORT', '1457'))
    with socket.create_connection((host, port), timeout=5) as stream:
        stream.settimeout(1)
        deadline, pending = time.monotonic() + 8, b''
        while time.monotonic() < deadline:
            try:
                chunk = stream.recv(16384)
                if not chunk:
                    break
                pending += chunk
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    decoder.feed(line.decode('ascii', errors='replace'))
                if len(pending) > 4096:
                    pending = b''
            except socket.timeout:
                continue
    return decoder.sample(datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'))


def main():
    path = Path(os.environ.get('KISERO_WIND_QUEUE', '/var/lib/kisero/wind.sqlite3'))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with sqlite3.connect(path) as db:
        os.chmod(path, 0o600)
        db.execute('CREATE TABLE IF NOT EXISTS samples (observed_at TEXT PRIMARY KEY, payload TEXT NOT NULL)')
        try:
            sample = collect()
            if sample:
                db.execute('INSERT OR IGNORE INTO samples VALUES (?, ?)', (sample['observedAt'], json.dumps(sample)))
                db.commit()
                print(json.dumps(sample), flush=True)
            else:
                print('No valid true wind and north-referenced direction; no sample fabricated.', flush=True)
        except OSError as error:
            print('Gateway unavailable: ' + str(error), flush=True)
        for stamp, payload in db.execute('SELECT observed_at, payload FROM samples ORDER BY observed_at').fetchall():
            request = urllib.request.Request(os.environ['KISERO_API_URL'].rstrip('/') + '/v1/sensors',
                data=payload.encode(), headers={'Authorization': 'Bearer ' + os.environ['KISERO_DEVICE_TOKEN'], 'Content-Type': 'application/json'}, method='POST')
            with urllib.request.urlopen(request, timeout=20) as result:
                accepted = json.load(result)
            if not accepted.get('accepted') or accepted.get('observedAt') != stamp:
                raise RuntimeError('Wind upload was not acknowledged')
            db.execute('DELETE FROM samples WHERE observed_at = ?', (stamp,))
            db.commit()
            print('Uploaded wind sample ' + stamp, flush=True)


if __name__ == '__main__':
    main()
