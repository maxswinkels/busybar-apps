#!/usr/bin/env python3
"""Railway: a night train crossing a quiet valley, looping on the BUSY Bar.

    python3 app.py                        # BUSY Bar over USB (always 10.0.4.20)
    python3 app.py --host 127.0.0.1:8080  # emulator or a Wi-Fi bar
    python3 app.py --brightness 100       # also hold the display brightness
    python3 app.py --test                 # draw the scene once and exit

The scene is a 30 second loop in the firmware's own .anim container, built from
the TypeScript source at https://github.com/echohack/busybar-railway. The app
downloads railway.anim from a pinned commit of that repository, checks its
SHA-256, keeps a copy next to app.py, and uploads it only when the bar does not
already hold this build. The bar then plays the loop on its own clock.

A higher-priority app removes the scene rather than covering it, so the app
sends the same draw again every few seconds, and the bar keeps the running loop
while the element is still there. Each draw renews a short element timeout, so
a stopped app leaves the bar idle instead of showing a frozen scene. Once a
minute the app checks that the bar still holds the scene (a firmware update can
clear it) and, with --brightness, that the brightness has not drifted.
"""
import argparse
import hashlib
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

APP = "railway"
PRIORITY = 20
ANIM = "railway.anim"
ANIM_COMMIT = "c0f43e5696790c54e74f0e169002b635adc169f3"
ANIM_URL = f"https://raw.githubusercontent.com/echohack/busybar-railway/{ANIM_COMMIT}/{ANIM}"
ANIM_SHA256 = "9c414463e816350a5c3c0e7bf05d1d6592b3733f5df4119f10acffe10a4ada55"
CACHE = Path(__file__).resolve().parent / ANIM
SIDECAR = "railway.sha"
UPLOAD_TIMEOUT = 180
ELEMENT_TIMEOUT = 30
CHECK_EVERY = 60


def log(message):
    print(f"[{APP}] {message}", flush=True)


def parse_args():
    parser = argparse.ArgumentParser(description="A night train crossing a quiet valley, looping on the BUSY Bar")
    parser.add_argument("--host", default="10.0.4.20", help="bar, emulator or manager host[:port] (default: 10.0.4.20)")
    parser.add_argument("--poll", type=float, default=5,
                        help="seconds between the draws that keep the scene up (default: 5)")
    parser.add_argument("--brightness", default=None,
                        help="hold the display brightness at 0-100 or auto (default: leave it alone)")
    parser.add_argument("--force-upload", action="store_true", help="upload even when the bar already has this build")
    parser.add_argument("--test", action="store_true", help="draw the scene once and exit")
    args = parser.parse_args()
    if args.poll <= 0:
        parser.error("--poll must be a positive number of seconds")
    if args.brightness is not None:
        if args.brightness != "auto" and not (args.brightness.isdigit() and int(args.brightness) <= 100):
            parser.error("--brightness must be 0-100 or auto")
        if args.brightness != "auto":
            args.brightness = str(int(args.brightness))
    return args


class Bar:
    def __init__(self, host):
        host = host if "://" in host else "http://" + host
        self.base = host.rstrip("/") + "/api"

    def request(self, method, path, body=None, content_type="application/json", timeout=10):
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(self.base + path, data=body, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()

    def version(self):
        return json.loads(self.request("GET", "/version"))

    def stored_sha(self):
        query = urllib.parse.urlencode({"path": f"/ext/user_assets/{APP}/{SIDECAR}"})
        try:
            return self.request("GET", "/storage/read?" + query).decode().strip()
        except urllib.error.HTTPError:
            return ""

    def upload(self, file, data, timeout):
        query = urllib.parse.urlencode({"application_name": APP, "file": file})
        self.request("POST", "/assets/upload?" + query, data, "application/octet-stream", timeout)

    def draw(self, timeout):
        element = {
            "id": "scene",
            "type": "animation",
            "path": ANIM,
            "loop": True,
            "await_previous_end": True,
            "opacity": 100,
            "x": 0,
            "y": 0,
            "align": "top_left",
            "display": "front",
            "timeout": timeout,
        }
        payload = {"application_name": APP, "priority": PRIORITY, "elements": [element]}
        self.request("POST", "/display/draw", json.dumps(payload).encode())

    def clear(self):
        self.request("DELETE", "/display/draw?" + urllib.parse.urlencode({"application_name": APP}), timeout=5)

    def brightness(self):
        return str(json.loads(self.request("GET", "/display/brightness")).get("value"))

    def set_brightness(self, value):
        self.request("POST", "/display/brightness?" + urllib.parse.urlencode({"value": value}))


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def load_anim():
    try:
        data = CACHE.read_bytes()
        if sha256(data) == ANIM_SHA256:
            return data
    except OSError:
        pass
    log(f"downloading {ANIM} from {ANIM_URL}")
    with urllib.request.urlopen(ANIM_URL, timeout=60) as response:
        data = response.read()
    if sha256(data) != ANIM_SHA256:
        raise ValueError(f"the downloaded {ANIM} does not match its pinned SHA-256")
    partial = CACHE.with_name(CACHE.name + ".part")
    try:
        partial.write_bytes(data)
        os.replace(partial, CACHE)
    except OSError as error:
        log(f"could not keep a copy at {CACHE}: {error}")
    return data


def ensure_uploaded(bar, force=False):
    if not force and bar.stored_sha() == ANIM_SHA256:
        return False
    data = load_anim()
    try:
        bar.clear()
    except urllib.error.HTTPError:
        pass
    bar.upload(ANIM, data, UPLOAD_TIMEOUT)
    bar.upload(SIDECAR, (ANIM_SHA256 + "\n").encode(), 10)
    log(f"uploaded {ANIM} ({len(data) / 1024:.0f} KB)")
    return True


def hold_brightness(bar, value):
    if value is None:
        return
    try:
        current = bar.brightness()
        if current != value:
            bar.set_brightness(value)
            log(f"brightness was {current}, set to {value}")
    except (urllib.error.URLError, OSError, ValueError) as error:
        log(f"brightness check failed: {error}")


def wait_for_bar(bar):
    while True:
        try:
            version = bar.version()
            log(f"BUSY Bar reachable at {bar.base} (api {version.get('api_semver')})")
            return
        except (urllib.error.URLError, OSError, ValueError) as error:
            log(f"BUSY Bar not reachable at {bar.base} ({error}), retrying in 10s")
            time.sleep(10)


def error_text(error):
    try:
        return error.read().decode("utf-8", "replace").strip()
    except (OSError, ValueError):
        return ""


def outranked(error):
    return error.code == 409 or "low priority" in error_text(error).lower()


def periodic_check(bar, brightness):
    try:
        ensure_uploaded(bar)
    except (urllib.error.URLError, OSError, ValueError) as error:
        log(f"scene check failed: {error}")
    hold_brightness(bar, brightness)


def watch(bar, poll, timeout, brightness):
    blocked_by = None
    checked = time.monotonic()
    log(f"renewing the scene every {poll:g}s with a {timeout}s element timeout")
    while True:
        time.sleep(poll)
        if time.monotonic() - checked >= CHECK_EVERY:
            checked = time.monotonic()
            periodic_check(bar, brightness)
        try:
            bar.draw(timeout)
            if blocked_by:
                log("screen is free again, scene redrawn" if blocked_by == "priority" else "bar is back, scene redrawn")
                blocked_by = None
        except urllib.error.HTTPError as error:
            if blocked_by:
                continue
            if outranked(error):
                blocked_by = "priority"
                log("a higher-priority app owns the screen, waiting")
            else:
                blocked_by = "error"
                log(f"draw failed: HTTP {error.code} {error_text(error)}")
        except (urllib.error.URLError, OSError, ValueError) as error:
            if not blocked_by:
                blocked_by = "error"
                log(f"draw failed: {error}")


def main():
    args = parse_args()
    bar = Bar(args.host)
    timeout = max(ELEMENT_TIMEOUT, int(args.poll * 4))

    wait_for_bar(bar)
    hold_brightness(bar, args.brightness)
    try:
        if not ensure_uploaded(bar, args.force_upload):
            log(f"{ANIM} already on the bar, skipping upload")
    except urllib.error.HTTPError as error:
        sys.exit(f"[{APP}] upload failed: HTTP {error.code} {error_text(error)}")
    except (urllib.error.URLError, OSError, ValueError) as error:
        sys.exit(f"[{APP}] could not get {ANIM}: {error}")

    try:
        bar.draw(timeout)
        log(f"drawn at priority {PRIORITY}")
    except urllib.error.HTTPError as error:
        if not outranked(error):
            sys.exit(f"[{APP}] draw failed: HTTP {error.code} {error_text(error)}")
        log("a higher-priority app owns the screen, will draw when it is free")
    if args.test:
        return

    for name in ("SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, name), lambda *_: sys.exit(0))
    try:
        watch(bar, args.poll, timeout, args.brightness)
    finally:
        log("stopping, clearing the scene")
        try:
            bar.clear()
        except (urllib.error.URLError, OSError):
            pass


if __name__ == "__main__":
    main()
