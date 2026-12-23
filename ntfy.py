#!/usr/bin/env python3
"""
ntfy multi-topic stream watcher with watchdog reconnect + desktop notifications.
The notification icon is embedded in this script (no favicon download).
"""

import base64
import json
import os
import shutil
import signal
import socket
import subprocess
import time
from datetime import datetime
from urllib.parse import quote

import requests

# ======================== CONFIG ========================
SERVER = "https://ntfy.linuxlab.work"
TOKEN = os.environ.get("NTFY_TOKEN", "tk_not_set")  # app token

# Topics to watch. Add/remove freely.
TOPICS = [
    "dockerbox",
    "forgejo",
    "media-vault",
    "pi-hole",
    "mcserver",
]

# Notify backend: "auto" | "notify-send" | "wall" | "print"
NOTIFY_BACKEND = "auto"

# Optional: paste base64 of a PNG to override the embedded SVG icon.
#   Get it with:  base64 -w0 ntfy-icon.png
#   Leave empty to use the built-in SVG icon below.
ICON_PNG_BASE64 = ""

ICON_DIR = os.path.expanduser("~/.cache/ntfy-watch")

READ_TIMEOUT = 90  # seconds — must exceed ntfy keepalive (~45s)
CONNECT_TIMEOUT = 10
MIN_BACKOFF = 1.0
MAX_BACKOFF = 30.0
# ==================================================================

# Embedded ntfy-style icon: teal speech bubble with white ">_"
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" xml:space="preserve" id="Layer_1" x="0" y="0" version="1.1" viewBox="0 0 512 512"><style>.st1{fill:#fff}</style><linearGradient id="SVGID_1_" x1="115.045" x2="142.93" y1="512.747" y2="491.741" gradientTransform="matrix(15.8584 0 0 -15.8584 -1816.246 8200.18)" gradientUnits="userSpaceOnUse"><stop offset="0" style="stop-color:#348878"/><stop offset="1" style="stop-color:#56bda8"/></linearGradient><path d="M441.8 64.8H84.7c-24.5 0-44.6 19-44.6 42.1l.3 285.3-6.7 38.4 95.6-28.8h312.4c24.5 0 44.6-19 44.6-42.1V106.9c.1-23.2-20-42.1-44.5-42.1" style="fill:url(#SVGID_1_)"/><path d="M78.1 32.7C40.9 32.7 9 62 9 99.2l.4 311.2-9.4 69 127.1-33.8H443c37.2 0 69.1-29.3 69.1-66.5V99.2c0-37.2-31.9-66.5-69-66.5zm0 46.9H443c13.1 0 22.1 9.5 22.1 19.6V379c0 10-9 19.8-22.1 19.6H120.2l-64.6 19.5.7-3.8-.4-315.1c0-10.1 9.1-19.6 22.2-19.6" class="st1"/><path d="M116.4 310.9v-34.8l73.1-38.7c2.4-1.2 4.6-2.1 6.8-2.7 2.3-.8 4.5-1.4 6.3-1.8l6-.6V230q-3-.3-6-1.2-2.85-.6-6.3-1.5c-2.2-.8-4.5-1.8-6.8-3l-73.1-38.7v-35.1l113 61.5v37.4z" class="st1"/><path d="M110.5 139.7v50.4l76.6 40.6.5.2-.5.2-76.6 40.6v50.1l8.2-4.5L235.1 254v-46.4zm11.8 21.7 101.2 55.1V245l-101.2 55.1v-19.4l69.6-36.8.1-.1c1.9-1 3.8-1.7 5.8-2.3h.1l.2-.1c2.1-.7 3.9-1.2 5.5-1.6l11.1-1.1v-15.2l-5.4-.5c-1.7-.2-3.5-.5-5.1-1.1h-.2l-.2-.1c-2-.4-3.9-.9-5.9-1.4-2-.7-4-1.6-5.9-2.6l-.1-.1-69.6-36.7zm152.3 137.4h120.7v32.6H274.6z" class="st1"/><path d="M268.7 292.1v46h132.4v-46zm11.7 13.4h109v19.2h-109z" class="st1"/></svg>"""

_stop = False
_icon_path = None


def _sig(*_):
    global _stop
    _stop = True


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- icon


def _ensure_icon():
    """Materialize the embedded icon to a file and return its path."""
    global _icon_path
    if _icon_path:
        return _icon_path

    os.makedirs(ICON_DIR, exist_ok=True)
    if ICON_PNG_BASE64:
        path = os.path.join(ICON_DIR, "icon.png")
        with open(path, "wb") as f:
            f.write(base64.b64decode(ICON_PNG_BASE64))
    else:
        path = os.path.join(ICON_DIR, "icon.svg")
        with open(path, "w", encoding="utf-8") as f:
            f.write(ICON_SVG)

    _icon_path = path
    log(f"icon ready: {path}")
    return path


# ---------------------------------------------------------------- notifications


def _has_display():
    return bool(
        os.environ.get("DISPLAY")
        or os.environ.get("WAYLAND_DISPLAY")
        or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    )


def _notify_send(title, body, urgency, timeout, icon=None):
    if not (shutil.which("notify-send") and _has_display()):
        return False
    cmd = ["notify-send", "-a", "ntfy", "-u", urgency, "-t", str(timeout)]
    if icon:
        cmd += ["-i", icon]
    cmd += [title, body]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception as e:
        log(f"notify-send failed: {e}")
        return False


def _notify_wall(title, body):
    if not shutil.which("wall"):
        return False
    try:
        subprocess.run(
            ["wall", "--nobanner"],
            input=f"{title}\n{body}\n".encode(),
            timeout=3,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception as e:
        log(f"wall failed: {e}")
        return False


def _dispatch_notify(msg):
    topic = msg.get("topic", "")
    title = msg.get("title") or topic or "ntfy"
    body = msg.get("message", "")
    priority = msg.get("priority", 3)
    click = msg.get("click")

    # ntfy priority → libnotify urgency + timeout (ms; 0 = never expire)
    if priority <= 2:
        urgency, timeout = "low", 3000
    elif priority == 3:
        urgency, timeout = "normal", 5000
    else:
        urgency, timeout = "critical", 0

    if topic:
        title = f"[{topic}] {title}"
    if click:
        body = f"{body}\n{click}" if body else click

    icon = _ensure_icon()

    if NOTIFY_BACKEND == "auto":
        if _notify_send(title, body, urgency, timeout, icon):
            return
        if _notify_wall(title, body):
            return
    elif NOTIFY_BACKEND == "notify-send":
        if _notify_send(title, body, urgency, timeout, icon):
            return
        log("notify-send unavailable — falling back to bell")
    elif NOTIFY_BACKEND == "wall":
        if _notify_wall(title, body):
            return
        log("wall unavailable — falling back to bell")

    print("\a", end="", flush=True)


# ---------------------------------------------------------------- ntfy plumbing


def on_message(msg):
    topic = msg.get("topic", "")
    title = msg.get("title") or ""
    body = msg.get("message", "")
    log(f"[{topic}] {title}{' — ' if title else ''}{body}")
    _dispatch_notify(msg)


def build_url(server, topics):
    path = ",".join(quote(t, safe="") for t in topics)
    return f"{server.rstrip('/')}/{path}/json"


def run_once():
    url = build_url(SERVER, TOPICS)
    headers = {"Accept": "application/x-ndjson"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"

    log(f"connecting: {url}")
    with requests.get(
        url, headers=headers, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)
    ) as r:
        r.raise_for_status()
        log(f"connected ({r.status_code})")
        # chunk_size=1 → yields the instant a newline arrives (no buffering delay)
        for line in r.iter_lines(chunk_size=1, decode_unicode=True):
            if _stop:
                return
            if not line:
                continue
            line = line.strip()
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                log(f"non-json line: {line!r}")
                continue
            event = msg.get("event")
            if event == "message":
                on_message(msg)
            elif event in ("open", "keepalive"):
                pass
            else:
                log(f"event={event}: {msg}")


def _sleep(seconds):
    end = time.time() + seconds
    while time.time() < end and not _stop:
        time.sleep(0.2)


def main():
    if not TOPICS:
        raise SystemExit("TOPICS list is empty — edit the config block")

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    log(f"watching topics: {', '.join(TOPICS)}  @ {SERVER}")
    log(f"notify backend: {NOTIFY_BACKEND}")

    _ensure_icon()  # write the icon to disk before the first message

    backoff = MIN_BACKOFF
    while not _stop:
        try:
            run_once()
            if _stop:
                break
            log("stream ended; reconnecting")
            backoff = MIN_BACKOFF
        except requests.HTTPError as e:
            log(f"HTTP error: {e} — retry in {backoff:.1f}s")
            _sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)
        except (requests.ConnectionError, requests.Timeout, socket.timeout) as e:
            log(f"connection error: {e} — retry in {backoff:.1f}s")
            _sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)
        except Exception as e:
            log(f"unexpected error: {e!r} — retry in {backoff:.1f}s")
            _sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)
    log("stopped")


if __name__ == "__main__":
    main()
