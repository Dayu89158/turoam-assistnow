"""Publish a checked one-day AssistNow file. All dates are UTC."""
import datetime as dt
import json
import os
import time
import urllib.request
import zlib
from pathlib import Path


OUT_DIR = Path("assistnow")
UBX_FILE = OUT_DIR / "assistnow.ubx"
MANIFEST_FILE = OUT_DIR / "assistnow_manifest.json"
LATEST_FILE = OUT_DIR / "latest.txt"
DAY = 86400
LIMIT = 65536
SCHEMA = "turoam-assistnow-manifest-v1"
KIND = "predictive_orbits_1day"


def inspect_ubx(data, now):
    """Apply the same MGA-ANO selection and expiry limits as the device bridge."""
    if not 0 < len(data) <= LIMIT:
        raise ValueError("UBX size outside the supported range")
    pos = frames = 0
    orbits = {}
    while pos < len(data):
        if pos + 8 > len(data) or data[pos:pos+3] != b"\xb5\x62\x13":
            raise ValueError("Invalid MGA header")
        end = pos + 6 + int.from_bytes(data[pos+4:pos+6], "little")
        if end + 2 > len(data):
            raise ValueError("Truncated MGA frame")
        a = b = 0
        for byte in data[pos+2:end]:
            a = (a + byte) & 255
            b = (b + a) & 255
        if data[end:end+2] != bytes((a, b)):
            raise ValueError("MGA checksum mismatch")
        if data[pos+3] == 0x20:
            p = data[pos+6:end]
            if len(p) != 76 or p[:2] != bytes(2) or not p[2]:
                raise ValueError("Invalid MGA-ANO payload")
            noon = int(dt.datetime(2000+p[4], p[5], p[6], 12, tzinfo=dt.timezone.utc).timestamp())
            key = p[3], p[2]
            if key[0] in (0, 2, 3, 5, 6) and abs(now-noon) < DAY:
                if key not in orbits or abs(now-noon) < abs(now-orbits[key]):
                    orbits[key] = noon
        pos = end + 2
        frames += 1

    if not 1 <= len(orbits) <= 160:
        raise ValueError("No usable orbit set or orbit count too large")
    # A previous UTC day's predictions may still work for a few hours.
    # Keep them on a failed refresh, but never publish them as today's set.
    today = now // DAY
    if any(noon // DAY != today for noon in orbits.values()):
        raise ValueError("Waiting for predictions dated today (UTC)")
    return frames, len(orbits), min(orbits.values()) + DAY


def manifest_for(data, now):
    frames, count, orbit_end = inspect_ubx(data, now)
    return {
        "schema": SCHEMA, "version": 1, "file": UBX_FILE.name, "assist_type": KIND,
        "generated_utc": now, "valid_from_utc": now,
        "valid_until_utc": min(now + 30 * 3600, orbit_end),
        "valid_hours": 30, "orbit_until_utc": orbit_end, "orbit_count": count,
        "size": len(data), "crc32": f"{zlib.crc32(data):08X}",
        "ubx_frames": frames, "mga_frames": frames,
        "source": "github_actions_ublox_assistnow",
    }


def current(now):
    try:
        meta = json.loads(MANIFEST_FILE.read_bytes())
        if not isinstance(meta, dict):
            return False
        stamp, end = meta.get("generated_utc"), meta.get("valid_until_utc")
        if (type(stamp) is not int or type(end) is not int or
                not 0 < stamp <= now < end <= stamp + 30 * 3600):
            return False
        raw = UBX_FILE.read_bytes()
        frames, _, orbit_end = inspect_ubx(raw, now)
        return (meta.get("schema") == SCHEMA and meta.get("version") == 1
                and meta.get("file") == UBX_FILE.name and meta.get("assist_type") == KIND
                and meta.get("valid_from_utc") == stamp and now < orbit_end
                and meta.get("size") == len(raw) and meta.get("crc32") == f"{zlib.crc32(raw):08X}"
                and meta.get("ubx_frames") == meta.get("mga_frames") == frames)
    except (OSError, ValueError, RecursionError):
        return False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch():
    url = os.environ.get("ASSISTNOW_DOWNLOAD_URL", "").strip()
    if not url.startswith("https://"):
        raise SystemExit("Set ASSISTNOW_DOWNLOAD_URL to the HTTPS AssistNow endpoint")
    try:
        with urllib.request.build_opener(NoRedirect()).open(url, timeout=60) as response:
            if response.status != 200:
                raise SystemExit("AssistNow download failed")
            return response.read(LIMIT + 1)
    except Exception as exc:
        # The URL may contain a credential. Never print it or the server response.
        raise SystemExit("AssistNow download failed: " + type(exc).__name__) from None


def main():
    if current(int(time.time())):
        print("Verified today's UTC predictions. Skipping provider request.")
        return
    data = fetch()
    now = int(time.time())
    meta = manifest_for(data, now)
    # Validate the entire set before changing any tracked file. The workflow
    # publishes all three together in a single commit only after success.
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    UBX_FILE.write_bytes(data)
    MANIFEST_FILE.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    LATEST_FILE.write_text(
        f"{now},{meta['valid_until_utc']},{meta['size']},{meta['crc32']}\n", encoding="ascii")
    end = dt.datetime.fromtimestamp(meta["valid_until_utc"], dt.timezone.utc)
    print(f"Published input checked: {meta['orbit_count']} orbits, usable until {end.isoformat()}")


if __name__ == "__main__":
    main()
