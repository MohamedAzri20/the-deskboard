"""
The DeskBoard - laptop side.

Runs on your Windows laptop and serves a live status page to your phone over Wi-Fi:
  - CPU / RAM / disk / network / battery / uptime  (psutil)
  - CPU & GPU temperature and GPU load            (LibreHardwareMonitor's web server)
  - Now playing + play/pause/next/previous         (Windows media controls)
  - Windows notifications                          (Windows notification listener)

Every data source is optional: if one isn't available, the rest keeps working
and the page shows what's missing.

Run:  python server.py
"""

import asyncio
import collections
import html
import concurrent.futures
import ctypes
import functools
import gc
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
import traceback
import faulthandler
from datetime import datetime, timezone
from pathlib import Path

import psutil
from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

APP_VERSION = "1.3.4"   # bump this with every GitHub release (the tag is v + this number)
# Where "Check for updates" looks. If you fork the project and publish your own releases, put YOUR repo here.
UPDATE_REPO = "MohamedAzri20/the-deskboard"
PORT = 8765
# "127.0.0.1" = only this laptop (and the phone over USB) can reach the dashboard.
# Change to "0.0.0.0" ONLY if you want to use the Wi-Fi link - that exposes it to your whole network.
HOST = "127.0.0.1"
# Direct Wi-Fi link (much faster than ADB over Wi-Fi). It serves ONLY the dashboard's /api/ data,
# ONLY to the phone's own Wi-Fi address (phone.json), and every request still needs the key.
LAN_TOUCHPAD_PORT = 8766
REMOTE_PORT = 8767  # Remote mode: only on the Tailscale address, only for your own Tailscale devices
PAGE_ORIGIN = f"http://localhost:{PORT}"  # the installed app's address; allowed to call the Wi-Fi link
LHM_URL = "http://127.0.0.1:8085/data.json"   # LibreHardwareMonitor -> Options -> Remote Web Server
# FROZEN = running as TheDeskBoard.exe (built with PyInstaller). Then the app's folder is where the .exe is
# (the installer puts dashboard.html etc. next to it, and settings/logs are kept there too).
FROZEN = bool(getattr(sys, "frozen", False))
HERE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
TOKEN_FILE = HERE / "key.txt"
FIRST_RUN = not TOKEN_FILE.exists()   # no key yet = brand-new install (the app shows a welcome note)
LOG_FILE = HERE / "dashboard.log"


def log(msg):
    """Print to the window and append to dashboard.log (so problems can be diagnosed later)."""
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass  # no console when started hidden with pythonw
    with _LOG_LOCK:
        try:
            _rotate_log_if_big()
            with LOG_FILE.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


LOG_MAX_BYTES = 5 * 1024 * 1024        # dashboard.log is started fresh after 5 MB...
OLD_LOG_FILE = HERE / "dashboard.old.log"  # ...and the previous one is kept here (only one)
_LOG_LOCK = threading.Lock()


def _rotate_log_if_big():
    """Call with _LOG_LOCK held. Moves a full dashboard.log to dashboard.old.log (replacing the older one)."""
    try:
        if LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            os.replace(LOG_FILE, OLD_LOG_FILE)
    except OSError:
        pass  # no log yet, or the old log is open in another program - try again next time


# ---- crash + freeze logging: started hidden there is no window, so anything that goes wrong must land in the log
BEAT = {"t": time.monotonic(), "frozen": False}


def _log_exception(prefix, exc_type, exc, tb):
    text = "".join(traceback.format_exception(exc_type, exc, tb)).rstrip()
    log(f"{prefix} {exc_type.__name__}: {exc}\n{text[-3000:]}")


def install_crash_logging():
    sys.excepthook = lambda t, e, tb: _log_exception("[crash]", t, e, tb)
    threading.excepthook = lambda a: _log_exception(f"[crash] thread {a.thread.name if a.thread else '?'}:",
                                                    a.exc_type, a.exc_value, a.exc_traceback)
    # Not faulthandler.enable() on Windows: there it also reports Windows errors that are caught and
    # recovered from (sound/COM code raises thousands), which filled dashboard.log with ~100 MB a day.
    # Real freezes are still caught by the watchdog below.
    if os.name != "nt":
        try:
            faulthandler.enable(open(LOG_FILE, "a", encoding="utf-8"), all_threads=True)
        except Exception:
            pass
    threading.Thread(target=_watchdog, name="watchdog", daemon=True).start()


def _watchdog():
    """If the main loop stops ticking for 15 s the dashboard is frozen: log where every thread is stuck."""
    while True:
        time.sleep(5)
        stuck = time.monotonic() - BEAT["t"]
        if stuck > 15 and not BEAT["frozen"]:
            BEAT["frozen"] = True
            log(f"[watchdog] the dashboard has been frozen for {stuck:.0f} s - where each part is stuck:")
            with _LOG_LOCK:  # opened only for the dump, so the log can still be rotated
                try:
                    with LOG_FILE.open("a", encoding="utf-8") as fh:
                        faulthandler.dump_traceback(fh, all_threads=True)
                except Exception:
                    pass
        elif stuck <= 15 and BEAT["frozen"]:
            BEAT["frozen"] = False
            log("[watchdog] the dashboard is responding again")


async def heartbeat_loop():
    while True:
        BEAT["t"] = time.monotonic()
        await asyncio.sleep(1)


def _loop_exception(loop, context):
    exc = context.get("exception")
    if exc is not None:
        _log_exception(f"[error] {context.get('message', 'background task')}:", type(exc), exc, exc.__traceback__)
    else:
        log(f"[error] {context.get('message')}")

# ---------------------------------------------------------------- optional Windows APIs
try:
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
    )
    HAVE_MEDIA = True
except Exception:
    HAVE_MEDIA = False

try:
    from winrt.windows.storage.streams import DataReader
    HAVE_ART = HAVE_MEDIA
except Exception:
    HAVE_ART = False

# volume control (pycaw). winrt uses a multithreaded COM apartment, so tell comtypes to match.
try:
    import sys as _sys
    _sys.coinit_flags = 0  # COINIT_MULTITHREADED - must be set before comtypes is imported
    from pycaw.pycaw import AudioUtilities
    HAVE_VOLUME = os.name == "nt"
except Exception:
    HAVE_VOLUME = False

# current album art, served at /api/art (bytes never go into the JSON state)
art = {"key": None, "version": 0, "bytes": None, "mime": "image/jpeg", "tries": 0, "last": 0.0}

try:
    from winrt.windows.ui.notifications import KnownNotificationBindings, NotificationKinds
    from winrt.windows.ui.notifications.management import (
        UserNotificationListener,
        UserNotificationListenerAccessStatus,
    )
    HAVE_NOTIF = True
except Exception:
    HAVE_NOTIF = False


state = {
    "system": {},
    "hw": {},
    "media": None,
    "notifications": [],
    "volume": None,
    "net": {"online": None, "ms": None},
    "shortcuts": [],
    "games": [],
    "spotify": {"status": "not set up"},
    "brightness": None,
    "link": {"usb": False, "wifi": False},
    "status": {
        "temps": "starting",
        "media": "ok" if HAVE_MEDIA else "not installed",
        "notifications": "starting" if HAVE_NOTIF else "not installed",
    },
}


# ---------------------------------------------------------------- lock state
def is_locked():
    """True while Windows shows the lock screen. The normal desktop can't be switched to while the
    secure (lock) desktop is active - a standard, side-effect-free check. None if unknown."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        u32 = ctypes.windll.user32
        u32.OpenDesktopW.restype = ctypes.c_void_p
        u32.OpenDesktopW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        u32.SwitchDesktop.argtypes = [ctypes.c_void_p]
        u32.CloseDesktop.argtypes = [ctypes.c_void_p]
        desk = u32.OpenDesktopW("Default", 0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
        if not desk:
            return True
        try:
            return not u32.SwitchDesktop(desk)
        finally:
            u32.CloseDesktop(desk)
    except Exception:
        return None


# ---------------------------------------------------------------- screen + lid watcher
# Windows tells registered windows when the display turns off/on/dims and when the lid opens/closes.
# While the screen is off or the lid is closed, mouse/keyboard input from the phone is ignored, so the
# dashboard never wakes the laptop by accident (that would drain the battery).
display = {"state": None, "lid": None}  # state: 0 off, 1 on, 2 dimmed;  lid: 0 closed, 1 open


def display_status():
    st, lid = display["state"], display["lid"]
    return {"screen": {0: "off", 1: "on", 2: "dimmed"}.get(st), "lid": {0: "closed", 1: "open"}.get(lid)}


def screen_is_off():
    return display["state"] == 0 or display["lid"] == 0


def _watch_display():
    import ctypes, uuid
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    LRESULT, WPARAM, LPARAM = ctypes.c_ssize_t, ctypes.c_size_t, ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_void_p, ctypes.c_uint, WPARAM, LPARAM)

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]

    def make_guid(text):
        u, g = uuid.UUID(text), GUID()
        g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
        g.Data4[:] = list(u.bytes[8:])
        return g

    class POWERBROADCAST_SETTING(ctypes.Structure):
        _fields_ = [("PowerSetting", GUID), ("DataLength", ctypes.c_uint32), ("Data", ctypes.c_ubyte * 4)]

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", ctypes.c_uint), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", ctypes.c_void_p), ("hIcon", ctypes.c_void_p), ("hCursor", ctypes.c_void_p),
                    ("hbrBackground", ctypes.c_void_p), ("lpszMenuName", ctypes.c_wchar_p), ("lpszClassName", ctypes.c_wchar_p)]

    GUID_DISPLAY = make_guid("6FE69556-704A-47A0-8F24-C28D936FDA47")  # GUID_CONSOLE_DISPLAY_STATE
    GUID_LID = make_guid("BA3E0F4D-B817-4094-A2D1-D56379E6A0F3")      # GUID_LIDSWITCH_STATE_CHANGE
    disp_key, lid_key = bytes(GUID_DISPLAY), bytes(GUID_LID)

    user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    kernel32.GetModuleHandleW.restype = ctypes.c_void_p
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = ctypes.c_uint16
    user32.CreateWindowExW.argtypes = [ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.RegisterPowerSettingNotification.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.c_uint32]
    user32.RegisterPowerSettingNotification.restype = ctypes.c_void_p
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT

    def proc(hwnd, msg, wparam, lparam):
        try:
            if msg == 0x0218 and wparam == 0x8013 and lparam:  # WM_POWERBROADCAST / PBT_POWERSETTINGCHANGE
                ps = ctypes.cast(lparam, ctypes.POINTER(POWERBROADCAST_SETTING)).contents
                key, value = bytes(ps.PowerSetting), ps.Data[0]
                if key == disp_key and display["state"] != value:
                    display["state"] = value
                    log(f"[screen] laptop screen is now {display_status()['screen']}")
                elif key == lid_key and display["lid"] != value:
                    display["lid"] = value
                    log(f"[screen] laptop lid is now {display_status()['lid']}")
                return 1
        except Exception:
            pass
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    callback = WNDPROC(proc)  # kept alive for the life of this thread
    hinst = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSW()
    wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = callback, hinst, "DeskDashboardPowerWatch"
    if not user32.RegisterClassW(ctypes.byref(wc)):
        raise OSError(f"RegisterClass failed ({ctypes.get_last_error()})")
    # a normal (never shown) window - message-only windows don't get these notifications reliably
    hwnd = user32.CreateWindowExW(0, "DeskDashboardPowerWatch", "The DeskBoard power watch", 0, 0, 0, 0, 0, None, None, hinst, None)
    if not hwnd:
        raise OSError(f"CreateWindow failed ({ctypes.get_last_error()})")
    for g in (GUID_DISPLAY, GUID_LID):
        user32.RegisterPowerSettingNotification(hwnd, ctypes.byref(g), 0)  # Windows sends the current value straight away
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


def start_display_watch():
    if os.name != "nt":
        return
    import threading

    def run():
        try:
            _watch_display()
        except Exception as exc:
            log(f"[screen] watcher unavailable ({exc}) - input won't be blocked when the screen is off")
    threading.Thread(target=run, name="display-watch", daemon=True).start()


# ---------------------------------------------------------------- system stats
async def system_loop():
    psutil.cpu_percent(None)  # first call primes the counter
    last_net = psutil.net_io_counters()
    last_t = time.monotonic()
    disk_path = os.environ.get("SystemDrive", "") + os.sep  # "C:\" on Windows, "/" elsewhere

    while True:
        await asyncio.sleep(1)
        now = time.monotonic()
        dt = max(now - last_t, 0.001)
        net = psutil.net_io_counters()
        vm = psutil.virtual_memory()

        try:
            disk = psutil.disk_usage(disk_path)
            disk_pct, disk_free = disk.percent, disk.free
        except Exception:
            disk_pct = disk_free = None

        try:
            bat = psutil.sensors_battery()
        except Exception:
            bat = None

        state["system"] = {
            "cpu": psutil.cpu_percent(None),
            "ram_pct": vm.percent,
            "ram_used": vm.used,
            "ram_total": vm.total,
            "disk_pct": disk_pct,
            "disk_free": disk_free,
            "down": (net.bytes_recv - last_net.bytes_recv) / dt,
            "up": (net.bytes_sent - last_net.bytes_sent) / dt,
            "battery": round(bat.percent) if bat else None,
            "charging": bool(bat.power_plugged) if bat else None,
            "uptime": time.time() - psutil.boot_time(),
            "locked": is_locked(),
        }
        last_net, last_t = net, now


# ---------------------------------------------------------------- temperatures (LibreHardwareMonitor)
def _num(value):
    """'52.0 °C' / '52,0 °C' / '12.3 %' -> 52.0 / 12.3"""
    try:
        return float(str(value).split()[0].replace(",", "."))
    except (ValueError, IndexError):
        return None


def _hw_kind(text, img):
    t, i = text.lower(), img.lower()
    if "cpu" in i:
        return "cpu"
    if any(x in i for x in ("nvidia", "ati", "amd", "gpu", "intel")):
        return "gpu"
    if any(x in t for x in ("geforce", "radeon", "graphics", "arc ")):
        return "gpu"
    if any(x in t for x in ("ryzen", "core i", "core ultra", "processor", "cpu")):
        return "cpu"
    return "other"


def _gpu_rank(text, img):
    """Prefer a dedicated GPU over integrated graphics."""
    s = (text + " " + img).lower()
    return 0 if any(x in s for x in ("nvidia", "geforce", "radeon", "ati")) else 1


def parse_lhm(root):
    sensors = []  # (kind, gpu_rank, hw_name, group, sensor_name, value)

    def walk(node, path):
        kids = node.get("Children") or []
        if not kids and len(path) >= 3:
            hw, group = path[2], path[-1]
            text, img = hw.get("Text", ""), hw.get("ImageURL", "")
            sensors.append((
                _hw_kind(text, img), _gpu_rank(text, img), text,
                group.get("Text", "").lower(), node.get("Text", "").lower(), _num(node.get("Value")),
            ))
        for kid in kids:
            walk(kid, path + [node])

    walk(root, [])
    sensors.sort(key=lambda s: s[1])  # dedicated GPU first

    def pick(kind, group, prefs):
        cands = [(name, val) for k, _, _, g, name, val in sensors if k == kind and g == group and val is not None]
        for pref in prefs:
            for name, val in cands:
                if name.startswith(pref):
                    return val
        if not cands:
            return None
        return max(v for _, v in cands) if group == "temperatures" else cands[0][1]

    def name_of(kind):
        return next((hw for k, _, hw, *_ in sensors if k == kind), None)

    return {
        "cpu_temp": pick("cpu", "temperatures", ("cpu package", "core (tctl/tdie)", "core max", "core average")),
        "gpu_temp": pick("gpu", "temperatures", ("gpu core", "gpu hot spot")),
        "gpu_load": pick("gpu", "load", ("gpu core", "d3d 3d")),
        "cpu_name": name_of("cpu"),
        "gpu_name": name_of("gpu"),
    }


async def lhm_loop():
    async with ClientSession(timeout=ClientTimeout(total=1.5)) as http:
        while True:
            try:
                async with http.get(LHM_URL) as resp:
                    data = await resp.json(content_type=None)
                state["hw"] = parse_lhm(data)
                state["status"]["temps"] = "ok"
            except Exception:
                state["hw"] = {}
                state["status"]["temps"] = "LibreHardwareMonitor not running"
            await asyncio.sleep(2)


# ---------------------------------------------------------------- now playing
KNOWN_APPS = {
    "spotify": "Spotify", "chrome": "Chrome", "msedge": "Edge", "firefox": "Firefox",
    "308046b0af4a39cb": "Firefox", "brave": "Brave", "opera": "Opera", "vlc": "VLC",
    "zunemusic": "Media Player", "microsoft.media.player": "Media Player", "applemusic": "Apple Music",
}


def _app_name(aumid):
    raw = (aumid or "").lower()
    for key, name in KNOWN_APPS.items():
        if key in raw:
            return name
    tail = (aumid or "").split("!")[-1]
    return tail[:-4] if tail.lower().endswith(".exe") else (tail or "Media")


def _sniff_mime(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


async def read_thumbnail(props):
    ref = props.thumbnail
    if ref is None:
        return None
    stream = await ref.open_read_async()
    try:
        size = int(stream.size)
        if not 0 < size <= 8_000_000:
            return None
        reader = DataReader(stream.get_input_stream_at(0))
        await reader.load_async(size)
        buf = bytearray(size)
        reader.read_bytes(buf)
        return bytes(buf)
    finally:
        try:
            stream.close()
        except Exception:
            pass


async def update_art(props, track_key):
    """Fetch art when the track changes. Apps often publish the art a moment after the
    title, so retry a few times while it's still missing."""
    if not HAVE_ART:
        return
    if track_key != art["key"]:
        art.update(key=track_key, bytes=None, tries=0, last=0.0)
        art["version"] += 1
    if art["bytes"] is not None:
        return
    # some apps (Spotify) publish the artwork late: try every second for 10 s, then every 5 s
    gap = 1 if art["tries"] < 10 else 5
    if time.monotonic() - art.get("last", 0.0) < gap:
        return
    art["last"] = time.monotonic()
    art["tries"] += 1
    try:
        data = await read_thumbnail(props)
        problem = None if data else ("app gave no artwork" if props.thumbnail is None else "artwork was empty")
    except Exception as exc:
        data, problem = None, f"{type(exc).__name__}: {exc}"
    if data:
        art["bytes"], art["mime"] = data, _sniff_mime(data)
        art["version"] += 1
        log(f"[art] got {len(data)} bytes ({art['mime']}) for '{track_key[1]}'")
    elif art["tries"] in (1, 10, 30):
        log(f"[art] try {art['tries']} for '{track_key[1]}': {problem}")


async def read_media(manager):
    session = manager.get_current_session()
    if session is None:
        return None

    props = await session.try_get_media_properties_async()
    info = session.get_playback_info()
    playing = info.playback_status == PlaybackStatus.PLAYING

    pos = dur = None
    try:
        tl = session.get_timeline_properties()
        dur = (tl.end_time - tl.start_time).total_seconds()
        pos = tl.position.total_seconds()
        if playing:
            updated = tl.last_updated_time
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            elapsed = (datetime.now(timezone.utc) - updated).total_seconds()
            if 0 <= elapsed < 3600:  # ignore apps that never set this
                pos += elapsed
        if dur <= 0:
            pos = dur = None
        else:
            pos = max(0.0, min(pos, dur))
    except Exception:
        pos = dur = None

    app_name = _app_name(session.source_app_user_model_id)
    await update_art(props, (app_name, props.title, props.artist))

    return {
        "title": props.title or "",
        "artist": props.artist or "",
        "album": props.album_title or "",
        "art": art["version"] if art["bytes"] else None,
        "app": app_name,
        "playing": playing,
        "position": pos,
        "duration": dur,
    }


async def media_loop():
    if not HAVE_MEDIA:
        return
    manager = None
    while True:
        try:
            if manager is None:
                manager = await MediaManager.request_async()
            state["media"] = await read_media(manager)
            state["status"]["media"] = "ok"
        except Exception:
            state["media"] = None
            state["status"]["media"] = "error reading media"
            manager = None
        await asyncio.sleep(1)


# ---------------------------------------------------------------- notifications
def _toast_texts(item):
    try:
        binding_name = KnownNotificationBindings.toast_generic
    except Exception:
        binding_name = "ToastGeneric"
    try:
        binding = item.notification.visual.get_binding(binding_name)
        return [t.text for t in binding.get_text_elements()] if binding else []
    except Exception:
        return []


NOTIF = {"listener": None, "hidden": set(), "told": False}


async def api_notif_clear(request):
    """Clear one notification (or all of them) - from the phone list AND from Windows' notification centre."""
    listener = NOTIF["listener"]
    if listener is None:
        return web.json_response({"ok": False, "error": "Notifications aren't available"}, status=409)
    try:
        body = await request.json()
    except Exception:
        body = {}
    # Windows often refuses to remove notifications for a program that isn't a Store app ("Element not found"),
    # so the dashboard also remembers what you cleared and stops showing it - whatever Windows does.
    try:
        ids = [n.get("id") for n in state.get("notifications") or []] if body.get("all") else [int(body.get("id"))]
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Unknown notification"}, status=400)
    NOTIF["hidden"].update(ids)
    state["notifications"] = [n for n in state.get("notifications") or [] if n.get("id") not in NOTIF["hidden"]]
    try:
        if body.get("all"):
            listener.clear_notifications()
        else:
            listener.remove_notification(ids[0])
    except Exception as exc:
        if not NOTIF["told"]:
            NOTIF["told"] = True
            log(f"[notifications] Windows keeps them in its notification centre ({exc.__class__.__name__}: {exc}) "
                "- they're hidden on the phone instead")
    if body.get("all"):
        log("[notifications] cleared all")
    return web.json_response({"ok": True})


async def notif_loop():
    if not HAVE_NOTIF:
        return
    try:
        listener = UserNotificationListener.current
        access = await listener.request_access_async()
    except Exception:
        state["status"]["notifications"] = "not supported on this PC"
        return
    if access != UserNotificationListenerAccessStatus.ALLOWED:
        state["status"]["notifications"] = "access denied in Windows settings"
        return

    state["status"]["notifications"] = "ok"
    NOTIF["listener"] = listener
    while True:
        try:
            items = await listener.get_notifications_async(NotificationKinds.TOAST)
            out = []
            for item in items:
                try:
                    app = item.app_info.display_info.display_name
                except Exception:
                    app = "Notification"
                texts = _toast_texts(item)
                try:
                    ts = item.creation_time.timestamp()
                except Exception:
                    ts = time.time()
                out.append({
                    "id": item.id,
                    "app": app,
                    "title": texts[0] if texts else "",
                    "body": " ".join(texts[1:3]),
                    "full": "\n".join(texts[1:])[:2000],  # whole message, shown when you open it on the phone
                    "time": ts,
                })
            NOTIF["hidden"] &= {n["id"] for n in out}   # forget the ones Windows no longer has
            out = [n for n in out if n["id"] not in NOTIF["hidden"]]
            out.sort(key=lambda n: n["time"], reverse=True)
            state["notifications"] = out[:8]
        except Exception:
            pass
        await asyncio.sleep(3)


# ---------------------------------------------------------------- laptop controls
SHORTCUTS_FILE = HERE / "shortcuts.json"
DEFAULT_CONFIG = {
    "buttons": [
        {"name": "Spotify", "icon": "\U0001F3B5", "target": "spotify:"},
        {"name": "Steam", "icon": "\U0001F3AE", "target": "steam://open/main"},
        {"name": "Games", "icon": "\U0001F579\uFE0F", "target": "games:"},
        {"name": "VLC", "icon": "\U0001F3AC", "target": "startmenu:VLC media player"},
        {"name": "Task Manager", "icon": "\U0001F4CA", "target": "taskmgr.exe"},
        {"name": "Settings", "icon": "\u2699\uFE0F", "target": "ms-settings:"},
    ],
    # games that aren't on Steam (Steam games are found automatically)
    # e.g. {"name": "Minecraft", "src": "Minecraft Launcher", "target": "startmenu:Minecraft Launcher"}
    "extra_games": [],
}


def load_config():
    """shortcuts.json in this folder - edit it to change the buttons on the Controls page."""
    if not SHORTCUTS_FILE.exists():
        SHORTCUTS_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        data = json.loads(SHORTCUTS_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"[shortcuts] shortcuts.json is not valid JSON ({exc}) - using defaults")
        data = DEFAULT_CONFIG
    if isinstance(data, list):  # older format: just a list of buttons
        data = {"buttons": data, "extra_games": []}
    ok = lambda i: isinstance(i, dict) and i.get("name") and i.get("target")
    return ([i for i in data.get("buttons", []) if ok(i)][:12],
            [i for i in data.get("extra_games", []) if ok(i)][:20])


def load_shortcuts():
    return load_config()[0]


# ---- finding apps and games on this laptop
def _start_menu_dirs():
    dirs = [Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
            Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "Microsoft/Windows/Start Menu/Programs",
            Path.home() / "Desktop", Path(os.environ.get("PUBLIC", "C:/Users/Public")) / "Desktop"]
    return [d for d in dirs if d.is_dir()]


def find_start_menu(name):
    """Find a Start-menu or desktop shortcut whose name contains `name` (exact name preferred)."""
    want = name.lower()
    best = None
    for d in _start_menu_dirs():
        for lnk in d.rglob("*.lnk"):
            stem = lnk.stem.lower()
            if stem == want:
                return str(lnk)
            if want in stem and "uninstall" not in stem and best is None:
                best = str(lnk)
    return best


def resolve_target(target):
    if target.startswith("startmenu:"):
        found = find_start_menu(target.split(":", 1)[1].strip())
        if not found:
            raise FileNotFoundError(f"no Start menu shortcut named '{target.split(':', 1)[1].strip()}'")
        return found
    return target


STEAM_SKIP = {"228980"}  # Steamworks Common Redistributables


def steam_games(roots=None):
    """Installed Steam games, read from Steam's library files (no Steam login needed)."""
    if roots is not None:
        return _scan_steam(roots)
    roots = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            roots.append(Path(winreg.QueryValueEx(k, "SteamPath")[0]))
    except Exception:
        pass
    roots += [Path("C:/Program Files (x86)/Steam"), Path("C:/Program Files/Steam")]
    return _scan_steam(roots)


def _scan_steam(roots):
    libraries, main_root = [], None
    for root in roots:
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            main_root = root  # art for every game lives in the main Steam folder, whatever drive the game is on
            libraries.append(root / "steamapps")
            for m in re.finditer(r'"path"\s+"([^"]+)"', vdf.read_text(encoding="utf-8", errors="replace")):
                libraries.append(Path(m.group(1).replace("\\\\", "\\")) / "steamapps")
            break
    games, seen = [], set()
    for lib in libraries:
        if not lib.is_dir():
            continue
        for acf in lib.glob("appmanifest_*.acf"):
            text = acf.read_text(encoding="utf-8", errors="replace")
            appid = re.search(r'"appid"\s+"(\d+)"', text)
            name = re.search(r'"name"\s+"([^"]+)"', text)
            idir = re.search(r'"installdir"\s+"([^"]+)"', text)
            if not (appid and name) or appid.group(1) in seen or appid.group(1) in STEAM_SKIP:
                continue
            if re.search(r"redistributable|proton|steam linux runtime|steamvr", name.group(1), re.I):
                continue
            seen.add(appid.group(1))
            games.append({"name": name.group(1), "target": f"steam://rungameid/{appid.group(1)}", "src": "Steam",
                          "appid": appid.group(1), "steam_root": str(main_root),
                          "dir": str(lib / "common" / idir.group(1)) if idir else None})
    return sorted(games, key=lambda g: g["name"].lower())


def all_games():
    games = steam_games() if os.name == "nt" else []
    have = {g["name"].lower() for g in games}
    for extra in load_config()[1]:
        short = extra["name"].lower().split(" (")[0]
        if any(short in h or h in short for h in have):
            continue  # already found on Steam
        try:
            resolve_target(extra["target"])
        except Exception:
            continue  # not installed - don't show a dead button
        proc = (extra.get("process") or "").lower() or None  # optional exe name, for Now playing
        if not proc and "minecraft" in extra["name"].lower():
            proc = "javaw.exe"  # Java Minecraft runs as javaw.exe (any other Java app would also count)
        games.append({"name": extra["name"], "target": extra["target"], "src": extra.get("src", "PC"), "process": proc})
    return games


GAMES = []  # full entries incl. targets; the phone only gets names
_speakers = None


# ---- all sound (pycaw / COM) work runs on ONE dedicated thread.
# Windows sound objects must be released on a thread that set COM up. Before this, Python's garbage
# collector sometimes freed them on a random worker thread (e.g. game detection) -> "access violation".
_AUDIO = {"pool": None, "thread": None, "last_full_gc": 0.0}


def _audio_thread_start():
    _AUDIO["thread"] = threading.get_ident()
    try:
        import comtypes
        comtypes.CoInitializeEx(0)  # COINIT_MULTITHREADED, same as the rest of the app
    except Exception:
        pass  # already set up on this thread - fine


def _audio_pool():
    if _AUDIO["pool"] is None:
        _AUDIO["pool"] = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="audio", initializer=_audio_thread_start)
    return _AUDIO["pool"]


def _audio_job(fn, *args, **kwargs):
    """Runs on the audio thread. Afterwards, free leftover sound objects HERE, not on some other thread."""
    try:
        return fn(*args, **kwargs)
    finally:
        now = time.monotonic()
        if now - _AUDIO["last_full_gc"] > 30:
            _AUDIO["last_full_gc"] = now
            gc.collect()
        else:
            gc.collect(1)  # young objects only - cheap


def on_audio_thread(fn):
    """Decorator: the function always runs on the audio thread (waits for the result, max 5 s)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if threading.get_ident() == _AUDIO["thread"]:
            return fn(*args, **kwargs)
        return _audio_pool().submit(_audio_job, fn, *args, **kwargs).result(timeout=5)
    return wrapper


async def audio_async(fn, *args):
    """Run a sound function on the audio thread without blocking the web server."""
    return await asyncio.get_running_loop().run_in_executor(_audio_pool(), _audio_job, fn, *args)


_SPK = {"enum": None, "id": None, "name": "", "checked": 0.0}


def _endpoint():
    """Volume control of the CURRENT default output (speakers, headphones, Bluetooth, HDMI...).
    Re-checked every second: before, the device found at start-up was kept, so after switching to
    headphones the slider kept changing the laptop speakers instead of what you were hearing."""
    global _speakers
    now = time.monotonic()
    if _speakers is None or now - _SPK["checked"] > 1.0:
        import comtypes
        if _SPK["enum"] is None:
            try:
                from pycaw.pycaw import IMMDeviceEnumerator
            except ImportError:
                from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
            _SPK["enum"] = comtypes.CoCreateInstance(comtypes.GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"),
                                                     IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
        dev = _SPK["enum"].GetDefaultAudioEndpoint(0, 1)  # eRender, eMultimedia = what Windows plays sound on
        dev_id = dev.GetId()
        _SPK["checked"] = now
        if _speakers is None or dev_id != _SPK["id"]:
            _speakers = AudioUtilities.CreateDevice(dev)
            try:
                name = str(_speakers.FriendlyName or "")
            except Exception:
                name = ""
            if _SPK["id"] is not None:
                log(f"[volume] sound now plays on: {name or 'another device'}")
            _SPK["id"], _SPK["name"] = dev_id, name
    return _speakers.EndpointVolume


@on_audio_thread
def read_volume():
    if not HAVE_VOLUME:
        return None
    global _speakers
    try:
        ep = _endpoint()
        return {"level": round(ep.GetMasterVolumeLevelScalar() * 100), "muted": bool(ep.GetMute()), "device": _SPK["name"]}
    except Exception:
        _speakers = None  # device unplugged mid-read - reconnect next time
        return None


@on_audio_thread
def set_volume(level=None, mute=None):
    global _speakers
    try:
        ep = _endpoint()
        ep.GetMute()   # still alive?
    except Exception:
        _speakers = None   # that device went away - use whatever Windows plays on now
        ep = _endpoint()
    if level is not None:
        level = round(max(0.0, min(100.0, level)))
        ep.SetMasterVolumeLevelScalar(level / 100, None)
        VOLWATCH.update(user_level=level, last=level, pending=None)
    if mute is not None:
        ep.SetMute(bool(mute), None)
    VOLWATCH["user_at"] = time.monotonic()   # a change made from the dashboard, not "something else"


@on_audio_thread
def toggle_mute():
    set_volume(mute=not _endpoint().GetMute())


@on_audio_thread
def step_volume(delta):
    set_volume(level=round(_endpoint().GetMasterVolumeLevelScalar() * 100) + delta)


# ---- volume lock: some apps raise the laptop's main volume by themselves. Teams in a cloud PC (Windows App /
# Windows 365) is the known one: its sounds play on the laptop through MsTeamsVdi.exe, which turns the volume up for
# every notification. The watcher logs every change the dashboard didn't make, with the apps that just started
# playing; with "Lock volume" on it puts the level back - but only when one of LOCK_APPS just started a sound, so the
# keyboard volume keys and Windows' own slider still work (those changes are kept as your new level).
LOCK_APPS = re.compile(r"teams|msrdc|vdi|rdclient|windows365|windowsapp", re.I)
VOLWATCH = {"user_level": None, "user_at": -1e9, "last": None, "dev": None, "active": set(), "started": {}, "pending": None}


@on_audio_thread
def volume_watch_step():
    if not HAVE_VOLUME:
        return
    global _speakers
    now = time.monotonic()
    try:
        ep = _endpoint()
        level = round(ep.GetMasterVolumeLevelScalar() * 100)
    except Exception:
        _speakers = None
        return
    active = set()
    for key, _proc, sess in _mixer_sessions():
        try:
            if sess.State == 1:   # playing right now
                active.add(key)
        except Exception:
            pass
    for key in active - VOLWATCH["active"]:
        VOLWATCH["started"][key] = now
    VOLWATCH["active"] = active
    VOLWATCH["started"] = {k: t for k, t in VOLWATCH["started"].items() if now - t < 10}
    if _SPK["id"] != VOLWATCH["dev"] or VOLWATCH["last"] is None:   # first look, or another device: its own level
        VOLWATCH.update(dev=_SPK["id"], last=level, user_level=level, pending=None)
        return
    if level != VOLWATCH["last"]:
        before = VOLWATCH["last"]
        VOLWATCH["last"] = level
        if now - VOLWATCH["user_at"] < 2.0:
            VOLWATCH["user_level"] = level   # made from the dashboard
        elif VOLWATCH["pending"] is None:
            VOLWATCH["pending"] = {"from": VOLWATCH["user_level"] if VOLWATCH["user_level"] is not None else before,
                                   "to": level, "at": now}
            fresh = sorted(k for k, t in VOLWATCH["started"].items() if now - t <= 3)
            log(f"[volume] changed by something else: {VOLWATCH['pending']['from']} -> {level}, "
                f"playing: {', '.join(sorted(active)) or 'nothing'}"
                + (f", just started: {', '.join(fresh)}" if fresh else ""))
        else:
            VOLWATCH["pending"]["to"] = level
    p = VOLWATCH["pending"]
    if not p:
        return
    if level == p["from"]:   # went back by itself
        VOLWATCH["pending"] = None
        return
    culprit = sorted(k for k, t in VOLWATCH["started"].items() if LOCK_APPS.search(k) and t >= p["at"] - 3)
    if SETTINGS.get("volume_lock") and p["to"] > p["from"] and culprit:
        set_volume(level=p["from"])
        log(f"[volume] lock: put back {p['to']} -> {p['from']} ({', '.join(culprit)})")
        VOLWATCH["pending"] = None
    elif now - p["at"] > 1.5:   # nothing to blame: keep it as your new level
        VOLWATCH.update(user_level=level, pending=None)


async def volume_watch_loop():
    await asyncio.sleep(20)
    while True:
        try:
            await audio_async(volume_watch_step)
        except Exception as exc:
            log(f"[volume] watcher: {exc.__class__.__name__}: {exc}")
            await asyncio.sleep(30)
        await asyncio.sleep(0.5)


def _audio_poll():
    return read_volume(), read_mic()


# ---- per-app volume (Windows volume mixer): one row per app, all of that app's sounds together
APP_NAMES = {"chrome": "Chrome", "msedge": "Edge", "firefox": "Firefox", "brave": "Brave", "opera": "Opera",
             "spotify": "Spotify", "discord": "Discord", "vlc": "VLC", "steam": "Steam", "steamwebhelper": "Steam",
             "javaw": "Minecraft (Java)", "whatsapp": "WhatsApp", "ms-teams": "Teams", "teams": "Teams", "zoom": "Zoom",
             "explorer": "Windows", "applicationframehost": "Windows app"}


def _app_label(proc_name):
    base = proc_name.rsplit(".", 1)[0]
    return APP_NAMES.get(base.lower(), base[:1].upper() + base[1:])


def _mixer_sessions():
    for sess in AudioUtilities.GetAllSessions():
        try:
            proc = sess.Process
            key = proc.name().lower() if proc else "_system"
            yield key, proc, sess
        except Exception:
            continue


@on_audio_thread
def mixer_list():
    apps = {}
    for key, proc, sess in _mixer_sessions():
        try:
            vol = sess.SimpleAudioVolume
            level, muted, active = round(vol.GetMasterVolume() * 100), bool(vol.GetMute()), sess.State == 1
        except Exception:
            continue
        a = apps.setdefault(key, {"id": key, "name": _app_label(proc.name()) if proc else "Windows alert sounds",
                                  "vol": 0, "muted": True, "active": False})
        a["vol"] = max(a["vol"], level)
        a["muted"] = a["muted"] and muted
        a["active"] = a["active"] or active
    # Only the apps here - the main laptop volume is the big slider on the Sound card.
    # "Windows alert sounds" is only beeps and dings.
    return sorted(apps.values(), key=lambda a: (not a["active"], a["id"] == "_system", a["name"].lower()))


@on_audio_thread
def mixer_set(app_id, level=None, muted=None):
    if app_id == "_master":
        set_volume(level, muted if muted is not None or level is None else level <= 0)
        return 1
    hit = 0
    for key, _proc, sess in _mixer_sessions():
        if key != app_id:
            continue
        vol = sess.SimpleAudioVolume
        if level is not None:
            vol.SetMasterVolume(max(0.0, min(1.0, level / 100)), None)
            if muted is None:
                muted = level <= 0   # 0% = really silent; moving it up again unmutes
        if muted is not None:
            vol.SetMute(bool(muted), None)
        hit += 1
    return hit


async def api_mixer(request):
    if not HAVE_VOLUME:
        return web.json_response({"ok": False, "error": "The mixer needs pycaw on Windows"}, status=503)
    if request.method == "GET":
        try:
            return web.json_response({"ok": True, "apps": await audio_async(mixer_list)})
        except Exception as exc:
            log(f"[mixer] couldn't read apps: {exc}")
            return web.json_response({"ok": False, "error": "Couldn't read the apps"}, status=500)
    try:
        body = await request.json()
        app_id = str(body["id"])[:80]
        level = None if body.get("vol") is None else float(body["vol"])
        muted = None if body.get("muted") is None else bool(body["muted"])
    except Exception:
        return web.json_response({"ok": False, "error": "send {id, vol 0-100 and/or muted}"}, status=400)
    try:
        if not await audio_async(mixer_set, app_id, level, muted):
            return web.json_response({"ok": False, "error": "That app isn't playing sound any more"}, status=404)
        if muted is not None:
            log(f"[mixer] {app_id} {'muted' if muted else 'unmuted'}")
        return web.json_response({"ok": True})
    except Exception as exc:
        log(f"[mixer] couldn't change {app_id}: {exc}")
        return web.json_response({"ok": False, "error": "Couldn't change that app"}, status=500)


# ---- Focus mode: while the phone's timer runs, mute the apps you picked (Discord, WhatsApp...) and put them back after.
# Only apps WE muted get unmuted again - an app you'd already muted yourself stays muted.
# Saved to focus.json so a crash or restart mid-focus still un-mutes them next start.
FOCUS_FILE = HERE / "focus.json"
FOCUS = {"active": False, "until": 0.0, "muted": []}


def _focus_save():
    _write_json(FOCUS_FILE, FOCUS)
    ids = set(SETTINGS["focus_apps"]) | set(FOCUS["muted"])
    state["focus"] = {"active": FOCUS["active"], "until": FOCUS["until"], "muted": list(FOCUS["muted"]),
                      "names": {i: "Windows alert sounds" if i == "_system" else _app_label(i) for i in ids}}


@on_audio_thread
def _focus_mute(apps):
    """Mute every sound session of these apps that isn't muted yet; returns the app ids we muted."""
    done = set()
    for key, _proc, sess in _mixer_sessions():
        if key not in apps:
            continue
        try:
            vol = sess.SimpleAudioVolume
            if not vol.GetMute():
                vol.SetMute(True, None)
                done.add(key)
        except Exception:
            continue
    return done


@on_audio_thread
def _focus_unmute(apps):
    for key, _proc, sess in _mixer_sessions():
        if key in apps:
            try:
                sess.SimpleAudioVolume.SetMute(False, None)
            except Exception:
                continue


async def focus_set(on, until=0.0):
    if on:
        FOCUS["active"], FOCUS["until"] = True, min(float(until), time.time() + 12 * 3600)
        if HAVE_VOLUME:
            got = await audio_async(_focus_mute, set(SETTINGS["focus_apps"]))
            FOCUS["muted"] = sorted(set(FOCUS["muted"]) | got)
    else:
        was = list(FOCUS["muted"])
        FOCUS["active"], FOCUS["until"], FOCUS["muted"] = False, 0.0, []
        if was and HAVE_VOLUME:
            await audio_async(_focus_unmute, set(was))
            log(f"[focus] off - unmuted {', '.join(was)}")
    _focus_save()


async def api_focus(request):
    try:
        body = await request.json()
        on, until = body.get("on") is True, float(body.get("until") or 0)
    except Exception:
        return web.json_response({"ok": False, "error": "send {on: true/false, until: seconds}"}, status=400)
    if on and until <= time.time():
        return web.json_response({"ok": False, "error": "until must be in the future"}, status=400)
    try:
        if on and not FOCUS["active"]:
            log(f"[focus] on until {time.strftime('%H:%M', time.localtime(until))} - muting {', '.join(SETTINGS['focus_apps']) or 'nothing'}")
        await focus_set(on, until)
    except Exception as exc:
        log(f"[focus] couldn't change ({exc.__class__.__name__}: {exc})")
        return web.json_response({"ok": False, "error": "Couldn't change the app sounds"}, status=500)
    return web.json_response({"ok": True, "focus": state["focus"]})


async def focus_loop():
    """Ends focus by itself when its time is up (phone off or gone), and mutes picked apps that open sound later."""
    saved = _read_json(FOCUS_FILE, {})
    if isinstance(saved, dict):
        FOCUS["muted"] = [str(m)[:80] for m in saved.get("muted") or [] if isinstance(m, str)][:20]
        FOCUS["active"] = saved.get("active") is True and float(saved.get("until") or 0) > time.time()
        FOCUS["until"] = float(saved.get("until") or 0) if FOCUS["active"] else 0.0
    if not FOCUS["active"] and FOCUS["muted"]:
        await focus_set(False)  # left over from a crash/restart: put the sound back
    _focus_save()
    while True:
        await asyncio.sleep(10)
        try:
            if FOCUS["active"] and time.time() > FOCUS["until"] + 30:
                log("[focus] time's up - ending focus")
                await focus_set(False)
            elif FOCUS["active"] and HAVE_VOLUME and SETTINGS["focus_apps"]:
                got = await audio_async(_focus_mute, set(SETTINGS["focus_apps"]) - set(FOCUS["muted"]))
                if got:
                    FOCUS["muted"] = sorted(set(FOCUS["muted"]) | got)
                    _focus_save()
        except Exception as exc:
            log(f"[focus] check failed ({exc.__class__.__name__}: {exc})")


MIC = {"want_muted": None, "count": 0}  # what you last chose on the phone; a mic plugged in later gets the same


def _mic_endpoints():
    """IAudioEndpointVolume for every ACTIVE recording device (built-in mic, headset, webcam...)."""
    import comtypes
    from comtypes import CLSCTX_ALL
    try:
        from pycaw.pycaw import IAudioEndpointVolume, IMMDeviceEnumerator
    except ImportError:
        from pycaw.api.endpointvolume import IAudioEndpointVolume
        from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
    enum = comtypes.CoCreateInstance(comtypes.GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"),  # MMDeviceEnumerator
                                     IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
    coll = enum.EnumAudioEndpoints(1, 1)  # eCapture, DEVICE_STATE_ACTIVE
    eps = []
    for i in range(coll.GetCount()):
        try:
            dev = coll.Item(i)
            # QueryInterface (not ctypes.cast): cast made a second wrapper around the same handle without
            # telling Windows, so both wrappers released it -> "access violation reading 0xFFFF..." spam.
            eps.append(dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None).QueryInterface(IAudioEndpointVolume))
        except Exception:
            pass
    return eps


@on_audio_thread
def read_mic():
    """muted = every mic is muted. If you muted from the phone and a new mic shows up unmuted, mute it too."""
    if not HAVE_VOLUME:
        return None
    try:
        eps = _mic_endpoints()
        if not eps:
            return {"muted": False, "count": 0}
        states = [bool(ep.GetMute()) for ep in eps]
        grew = MIC["count"] > 0 and len(eps) > MIC["count"]
        MIC["count"] = len(eps)
        if MIC["want_muted"] and not all(states):
            if grew:  # a new mic (headset, webcam) was plugged in while you had muted from the phone
                for ep, m in zip(eps, states):
                    if not m:
                        ep.SetMute(True, None)
                log("[control] new mic plugged in - muted it too")
                states = [True] * len(eps)
            else:  # you unmuted it somewhere else (Windows, Teams...) - respect that
                MIC["want_muted"] = False
        return {"muted": all(states), "count": len(eps)}
    except Exception:
        return None


def _set_mics(want):
    """Audio thread. want=None toggles. Returns (muted, number of mics)."""
    eps = _mic_endpoints()
    if not eps:
        return False, 0
    now_all = all(bool(ep.GetMute()) for ep in eps)
    mute = (not now_all) if want is None else bool(want)
    for ep in eps:
        ep.SetMute(mute, None)
    MIC["want_muted"] = mute
    state["mic"] = read_mic()
    return mute, len(eps)


async def api_mic(request):
    """Mute / unmute ALL microphones together (so a headset mic can't slip through)."""
    if not HAVE_VOLUME:
        return web.json_response({"ok": False, "error": "pycaw not installed"}, status=503)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        mute, count = await audio_async(_set_mics, body.get("muted"))
        if count == 0:
            return web.json_response({"ok": False, "error": "No microphone found"}, status=404)
        log(f"[control] {count} mic(s) {'muted' if mute else 'unmuted'}")
        return web.json_response({"ok": True, "muted": mute, "count": count})
    except Exception as exc:
        log(f"[control] mic failed: {exc}")
        return web.json_response({"ok": False, "error": "Couldn't change the mic"}, status=500)


def _press(*vks):
    """Press and release keys (e.g. Win + PrintScreen) using the Windows keyboard API."""
    import ctypes
    user32 = ctypes.windll.user32
    for vk in vks:
        user32.keybd_event(vk, 0, 0, 0)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, 2, 0)  # KEYEVENTF_KEYUP


def do_action(name):
    import ctypes
    user32 = ctypes.windll.user32
    if name == "lock":
        user32.LockWorkStation()
    elif name == "screen_off":
        user32.PostMessageW(0xFFFF, 0x0112, 0xF170, 2)  # broadcast: monitor power off
    elif name == "screen_on":
        if display["lid"] == 0:
            raise RuntimeError("The laptop lid is closed")
        mouse_move(1, 0)
        mouse_move(-1, 0)  # any input wakes the display
    elif name == "screenshot":
        if screen_is_off():
            raise RuntimeError("The laptop screen is off - wake it first")
        _press(0x5B, 0x2C)  # Win + PrintScreen -> saved to Pictures\Screenshots
    elif name == "mute":
        if HAVE_VOLUME:
            toggle_mute()
        else:
            _press(0xAD)
    elif name in ("vol_up", "vol_down"):
        if HAVE_VOLUME:  # change the level directly - a volume key press would wake a sleeping screen
            step_volume(5 if name == "vol_up" else -5)
        elif screen_is_off():
            raise RuntimeError("The laptop screen is off - wake it first")
        else:
            _press(0xAF if name == "vol_up" else 0xAE)
    else:
        raise ValueError("unknown action")


# ---- real icons: pulled from the programs on this laptop, cached in the icons folder
ICON_DIR = HERE / "icons"


def _run_ps(command):
    import subprocess
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    out = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True,
                         text=True, timeout=15, creationflags=flags)
    return out.stdout.strip()


def lnk_target(lnk):
    safe = str(lnk).replace("'", "''")
    return _run_ps(f"(New-Object -ComObject WScript.Shell).CreateShortcut('{safe}').TargetPath") or None


def _steam_root():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            return Path(winreg.QueryValueEx(k, "SteamPath")[0])
    except Exception:
        return None


KNOWN_EXES = {
    "spotify:": lambda: [Path(os.environ.get("APPDATA", "")) / "Spotify" / "Spotify.exe"],
    "steam://": lambda: [p / "steam.exe" for p in (_steam_root(), Path("C:/Program Files (x86)/Steam")) if p],
}


def exe_for(target):
    """Best guess at the program file behind a shortcut target, for its icon."""
    for prefix, paths in KNOWN_EXES.items():
        if target.startswith(prefix):
            return next((str(p) for p in paths() if p.is_file()), None)
    if target.startswith("startmenu:"):
        lnk = find_start_menu(target.split(":", 1)[1].strip())
        return lnk_target(lnk) if lnk else None
    if target.lower().endswith(".lnk"):
        return lnk_target(target)
    if target.lower().endswith(".exe"):
        return target if Path(target).is_file() else shutil.which(target)
    return None


# Microsoft Store apps have picture files instead of a program icon: target -> Store package name
APPX_ICONS = {"spotify:": "SpotifyAB.SpotifyMusic", "ms-settings:": "windows.immersivecontrolpanel"}


def _powershell(script, env_extra, timeout=30):
    env = {**os.environ, **env_extra}
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                       env=env, capture_output=True, timeout=timeout,
                       creationflags=0x08000000 if os.name == "nt" else 0)
    return r.returncode


def _save_png(src, out):
    from PIL import Image
    im = Image.open(src).convert("RGBA")
    if im.width > 128 or im.height > 128:
        im.thumbnail((128, 128), Image.LANCZOS)
    im.save(out, "PNG")


def _ico_png(path, out):
    from icoextract import IconExtractor
    from PIL import Image
    im = Image.open(IconExtractor(str(path)).get_icon(num=0))
    sizes = im.info.get("sizes") or {im.size}
    im.size = max(sizes)  # the ICO holds several sizes; take the sharpest
    im = im.convert("RGBA")
    if im.width > 128:
        im = im.resize((128, 128), Image.LANCZOS)
    im.save(out, "PNG")


def exe_icon_png(exe, out):
    try:
        _ico_png(exe, out)
        return
    except Exception:
        pass
    # Windows' own programs (Task Manager...) keep their full-size icons in C:\Windows\SystemResources\<name>.mun
    mun = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "SystemResources" / (Path(exe).name + ".mun")
    try:
        if mun.is_file():
            _ico_png(mun, out)
            return
    except Exception:
        pass
    # last resort: ask Windows for the program's icon (small, but it's the real one)
    tmp = out.with_suffix(".tmp.png")
    code = _powershell("Add-Type -AssemblyName System.Drawing; "
                       "$i = [System.Drawing.Icon]::ExtractAssociatedIcon($env:DD_IN); "
                       "$i.ToBitmap().Save($env:DD_OUT, [System.Drawing.Imaging.ImageFormat]::Png)",
                       {"DD_IN": str(exe), "DD_OUT": str(tmp)})
    if code != 0 or not tmp.is_file():
        raise FileNotFoundError(f"no icon in {Path(exe).name}")
    _save_png(tmp, out)
    tmp.unlink()


def appx_icon_png(package, out):
    """The app's own logo from its Microsoft Store package (the see-through 'unplated' one when there is one)."""
    tmp = out.with_suffix(".tmp.png")
    script = r"""
$p = Get-AppxPackage -Name $env:DD_PKG | Select-Object -First 1
if (-not $p) { exit 2 }
[xml]$m = Get-Content -LiteralPath (Join-Path $p.InstallLocation 'AppxManifest.xml')
$ve = @($m.Package.Applications.Application)[0].VisualElements
$rel = $ve.Square44x44Logo
if (-not $rel) { $rel = $ve.Square150x150Logo }
if (-not $rel) { exit 3 }
$full = Join-Path $p.InstallLocation $rel
$base = [IO.Path]::GetFileNameWithoutExtension($full)
$f = Get-ChildItem -LiteralPath (Split-Path $full) -Filter "$base*.png" |
     Where-Object { $_.Name -notmatch 'contrast|light' } |
     Sort-Object @{ e = { $_.Name -match 'unplated' }; Descending = $true }, @{ e = { $_.Length }; Descending = $true } |
     Select-Object -First 1
if (-not $f) { exit 4 }
Copy-Item -LiteralPath $f.FullName -Destination $env:DD_OUT -Force
"""
    code = _powershell(script, {"DD_PKG": package, "DD_OUT": str(tmp)})
    if code != 0 or not tmp.is_file():
        raise FileNotFoundError(f"no Store app logo (code {code})")
    _save_png(tmp, out)
    tmp.unlink()


def steam_art(game):
    """Steam keeps banner art for every installed game in appcache/librarycache."""
    root = Path(game.get("steam_root", ""))
    lc, appid = root / "appcache" / "librarycache", game.get("appid")
    if not (appid and lc.is_dir()):
        return None
    for name in (f"{appid}_header.jpg", f"{appid}_library_hero.jpg", f"{appid}_library_600x900.jpg"):
        if (lc / name).is_file():
            return lc / name
    folder = lc / appid  # newer Steam layout: one folder per game
    if folder.is_dir():
        for pattern in ("header.jpg", "library_header.jpg", "library_hero.jpg", "library_600x900.jpg"):
            hits = list(folder.rglob(pattern))
            if hits:
                return hits[0]
        jpgs = sorted(folder.rglob("*.jpg"), key=lambda f: f.stat().st_size, reverse=True)
        if jpgs:
            return jpgs[0]
    return None


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "x"


def build_icons(buttons, games):
    """Returns ({button index: file}, {game index: file}). Failures just keep the emoji/letter."""
    ICON_DIR.mkdir(exist_ok=True)
    btn_icons, game_icons = {}, {}
    for i, b in enumerate(buttons):
        out = ICON_DIR / f"btn-{_slug(b['name'])}.png"
        try:
            if b.get("icon_file") and Path(b["icon_file"]).is_file():
                btn_icons[i] = Path(b["icon_file"])
                continue
            if not out.is_file():
                exe = exe_for(b["target"]) or (shutil.which(b["target"]) if b["target"].lower().endswith(".exe") else None)
                appx = next((pkg for pre, pkg in APPX_ICONS.items() if b["target"].startswith(pre)), None)
                if exe:
                    exe_icon_png(exe, out)
                elif appx:
                    appx_icon_png(appx, out)
                else:
                    continue
            btn_icons[i] = out
        except Exception as exc:
            log(f"[icons] {b['name']}: no icon ({type(exc).__name__}: {exc})")
    for i, g in enumerate(games):
        try:
            if g.get("appid"):
                art = steam_art(g)
                if art:
                    game_icons[i] = art
                continue
            out = ICON_DIR / f"game-{_slug(g['name'])}.png"
            if not out.is_file():
                exe = exe_for(g["target"])
                if not exe:
                    continue
                exe_icon_png(exe, out)
            game_icons[i] = out
        except Exception as exc:
            log(f"[icons] {g['name']}: no icon ({type(exc).__name__}: {exc})")
    return btn_icons, game_icons


ICONS = {"btn": {}, "game": {}}


async def controls_loop():
    state["shortcuts"] = [{"name": i["name"], "icon": i.get("icon", ""), "games": i["target"] == "games:"}
                          for i in load_shortcuts()]
    try:
        games = await asyncio.get_running_loop().run_in_executor(None, all_games)
    except Exception as exc:
        games = []
        log(f"[games] could not read games: {exc}")
    state["games"] = [{"name": g["name"], "src": g["src"]} for g in games]
    GAMES[:] = games
    log(f"[games] found {len(games)}: " + ", ".join(g["name"] for g in games))
    if os.name == "nt":
        try:
            btn_icons, game_icons = await asyncio.get_running_loop().run_in_executor(
                None, build_icons, load_shortcuts(), games)
            ICONS["btn"], ICONS["game"] = btn_icons, game_icons
            stamp = int(time.time())
            for i, item in enumerate(state["shortcuts"]):
                if i in btn_icons:
                    item["img"] = f"/api/icon/btn/{i}?v={stamp}"
            for i, item in enumerate(state["games"]):
                if i in game_icons:
                    item["img"] = f"/api/icon/game/{i}?v={stamp}"
                    item["banner"] = games[i].get("appid") is not None
            log(f"[icons] {len(btn_icons)} app icons, {len(game_icons)} game images")
        except Exception as exc:
            log(f"[icons] failed: {exc}")
    state["status"]["volume"] = "ok" if HAVE_VOLUME else "pycaw not installed (buttons still work)"
    while True:
        try:
            state["volume"], state["mic"] = await audio_async(_audio_poll)
        except Exception:
            pass
        await asyncio.sleep(1)


NET_FILE = HERE / "net_usage.json"
NET = {"samples": [], "io": None, "rate": (0.0, 0.0), "day": None, "down": 0, "up": 0, "saved": 0.0}


def _load_net_usage():
    try:
        d = json.loads(NET_FILE.read_text(encoding="utf-8"))
        if d.get("day") == time.strftime("%Y-%m-%d"):
            NET.update(day=d["day"], down=int(d["down"]), up=int(d["up"]))
    except Exception:
        pass


def _count_usage():
    """Today's download/upload on the laptop (all apps), from the network counters."""
    io = psutil.net_io_counters()
    now, today = time.monotonic(), time.strftime("%Y-%m-%d")
    if NET["day"] != today:
        NET.update(day=today, down=0, up=0)
    if NET["io"] is not None:
        t0, r0, s0 = NET["io"]
        dr, ds = io.bytes_recv - r0, io.bytes_sent - s0
        if dr >= 0 and ds >= 0:  # counters reset after sleep/restart -> skip that tick
            NET["down"] += dr
            NET["up"] += ds
            NET["rate"] = (dr / max(now - t0, 0.5), ds / max(now - t0, 0.5))
    NET["io"] = (now, io.bytes_recv, io.bytes_sent)
    if now - NET["saved"] > 60:
        NET["saved"] = now
        try:
            NET_FILE.write_text(json.dumps({"day": NET["day"], "down": NET["down"], "up": NET["up"]}), encoding="utf-8")
        except Exception:
            pass


async def net_loop():
    """Internet health: a tiny check every 3 s (about 1 KB/min). Ping, jitter and loss over the last 5 minutes."""
    _load_net_usage()
    async with ClientSession(timeout=ClientTimeout(total=3)) as http:
        while True:
            start = time.monotonic()
            ms = None
            try:
                async with http.get("http://www.gstatic.com/generate_204") as resp:
                    if resp.status in (200, 204):
                        ms = round((time.monotonic() - start) * 1000)
            except Exception:
                pass
            samples = NET["samples"]
            samples.append(ms)
            del samples[:-100]
            ok = [x for x in samples if x is not None]
            jitter = (sum(abs(a - b) for a, b in zip(ok, ok[1:])) / (len(ok) - 1)) if len(ok) > 1 else None
            try:
                _count_usage()
            except Exception:
                pass
            state["net"] = {"online": ms is not None, "ms": ms,
                            "avg": round(sum(ok) / len(ok)) if ok else None,
                            "jitter": round(jitter) if jitter is not None else None,
                            "loss": round(100 * (len(samples) - len(ok)) / len(samples), 1),
                            "history": samples[-60:],
                            "rate": [round(NET["rate"][0]), round(NET["rate"][1])],
                            "today": [NET["down"], NET["up"]],
                            "speed": SPEED}
            await asyncio.sleep(max(0.2, 3 - (time.monotonic() - start)))


SPEED = {"running": False, "down": None, "up": None, "ms": None, "at": None, "error": None, "phase": None}


async def _speedtest():
    """Download ~25 MB and upload ~5 MB to Cloudflare's speed test (free, no account). Uses ~30 MB of data."""
    SPEED.update(running=True, error=None, phase="download")
    try:
        async with ClientSession(timeout=ClientTimeout(total=40)) as http:
            t0 = time.monotonic()
            got = 0
            async with http.get("https://speed.cloudflare.com/__down", params={"bytes": 25_000_000}) as resp:
                async for chunk in resp.content.iter_chunked(65536):
                    got += len(chunk)
            down = got * 8 / (time.monotonic() - t0) / 1e6
            SPEED.update(down=round(down, 1), phase="upload")
            data = os.urandom(5_000_000)
            t0 = time.monotonic()
            async with http.post("https://speed.cloudflare.com/__up", data=data) as resp:
                await resp.read()
            up = len(data) * 8 / (time.monotonic() - t0) / 1e6
            SPEED.update(up=round(up, 1), ms=state.get("net", {}).get("avg"), at=time.time())
            log(f"[speed] down {down:.1f} Mbps, up {up:.1f} Mbps")
    except Exception as exc:
        SPEED["error"] = "Speed test failed - check the connection"
        log(f"[speed] failed: {exc.__class__.__name__}")
    finally:
        SPEED.update(running=False, phase=None)


async def api_speedtest(request):
    if SPEED["running"]:
        return web.json_response({"ok": False, "error": "Already running"}, status=409)
    asyncio.create_task(_speedtest())
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- now playing: which game is running + play time
PLAY_FILE = HERE / "playtime.json"
PLAY = {"cur": None, "tick": None, "totals": None, "saved": 0.0}


def _load_play():
    try:
        PLAY["totals"] = json.loads(PLAY_FILE.read_text(encoding="utf-8"))
    except Exception:
        PLAY["totals"] = {}


def _save_play():
    try:
        PLAY_FILE.write_text(json.dumps(PLAY["totals"], indent=1, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _detect_game():
    """Index in GAMES of the game that's running, or None. Steam games: any process inside the game's folder.
    While a game runs, only that one process is checked (cheap), not every process on the laptop."""
    cur = PLAY["cur"]
    if cur and cur.get("pid"):
        try:
            p = psutil.Process(cur["pid"])
            if p.is_running() and p.create_time() == cur.get("ctime"):
                return cur["idx"]
        except (psutil.Error, OSError):
            pass
    found = _scan_for_game()
    return found


def _scan_for_game():
    dirs = [(i, g["dir"].lower().rstrip("\\/") + os.sep) for i, g in enumerate(GAMES) if g.get("dir")]
    procs = {g["process"]: i for i, g in enumerate(GAMES) if g.get("process")}
    for p in psutil.process_iter():
        try:
            name = p.name().lower()
            if name in procs:
                _remember_pid(p)
                return procs[name]
            if not dirs or name in PROTECTED_PROCS:
                continue
            exe = (p.exe() or "").lower()
        except (psutil.Error, OSError):
            continue
        for i, d in dirs:
            if exe.startswith(d):
                _remember_pid(p)
                return i
    return None


_last_pid = {}


def _remember_pid(p):
    try:
        _last_pid.update(pid=p.pid, ctime=p.create_time())
    except (psutil.Error, OSError):
        _last_pid.clear()


def _play_state():
    tot = PLAY["totals"] or {}
    by_name = {g["name"]: i for i, g in enumerate(GAMES)}
    cur = PLAY["cur"]
    recent = sorted(tot.items(), key=lambda kv: kv[1].get("last", 0), reverse=True)[:8]
    return {"cur": ({"name": cur["name"], "idx": cur["idx"], "since": cur["start"],
                     "total": round(tot.get(cur["name"], {}).get("secs", 0))} if cur else None),
            "recent": [{"name": n, "idx": by_name.get(n), "secs": round(v.get("secs", 0)), "last": v.get("last")}
                       for n, v in recent]}


async def game_loop():
    """Every 5 s: is one of your games running? Keeps play time per game in playtime.json (stays on this laptop)."""
    _load_play()
    loop = asyncio.get_running_loop()
    await asyncio.sleep(5)  # let the games list load first
    while True:
        try:
            idx = await loop.run_in_executor(None, _detect_game) if GAMES else None
        except Exception:
            idx = None
        now = time.time()
        cur = PLAY["cur"]
        name = GAMES[idx]["name"] if idx is not None and idx < len(GAMES) else None
        if cur and cur["name"] != name:  # stopped (or switched game)
            log(f"[games] stopped {cur['name']} after {round((now - cur['start']) / 60)} min")
            PLAY["cur"] = cur = None
            release_all_game_keys()  # its steering setup ends here - let go of anything still held
            _save_play()
        if name and not cur:
            PLAY["cur"] = cur = {"name": name, "idx": idx, "start": now, "pid": _last_pid.get("pid"), "ctime": _last_pid.get("ctime")}
            PLAY["tick"] = now
            entry = PLAY["totals"].setdefault(name, {"secs": 0, "sessions": 0})
            entry["sessions"] = entry.get("sessions", 0) + 1
            log(f"[games] playing {name}")
            release_all_game_keys()
            if steer_for():
                log(f"[steer] using the saved setup for {name}: {steer_keys()}")
        if cur:
            entry = PLAY["totals"].setdefault(name, {"secs": 0, "sessions": 1})
            entry["secs"] = entry.get("secs", 0) + max(0.0, min(now - (PLAY["tick"] or now), 30))  # cap gaps (sleep)
            entry["last"] = now
            PLAY["tick"] = now
            if now - PLAY["saved"] > 60:
                PLAY["saved"] = now
                _save_play()
        state["playing"] = _play_state()
        await asyncio.sleep(5)


# ---------------------------------------------------------------- settings (Settings on the Tools page)
# Saved in settings.json on this laptop (private, never uploaded - see .gitignore).
SETTINGS_FILE = HERE / "settings.json"
PAGE_IDS = ("home", "today", "ctl", "tp", "tools")
TOOL_IDS = ("steer", "procs", "net", "play", "gh", "peek", "timer")
CARD_IDS = ("music", "gameCard", "notifs", "volCard", "sysCard", "appsCard", "calCard", "todoCard", "relCard", "fxCard",
            "siteCard")
ACCENTS = ("blue", "green", "purple", "pink", "orange", "teal", "red")
# Card grid: which cards each page can arrange (Game mode takes the Notifications card's place while you play)
GRID_CARDS = {"home": ("music", "notifs"), "today": ("calCard", "todoCard", "relCard", "fxCard", "siteCard"),
              "ctl": ("volCard", "sysCard", "appsCard")}


def _clean_grid(raw):
    """{page: [[card, width 2-12 of 12 columns, height 1-2 rows], ...]} - only known cards, each once, all of them."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for page, allowed in GRID_CARDS.items():
        rows = raw.get(page)
        if not isinstance(rows, list):
            continue
        seen, clean = set(), []
        for r in rows:
            if (isinstance(r, list) and len(r) == 3 and r[0] in allowed and r[0] not in seen
                    and type(r[1]) is int and 2 <= r[1] <= 12 and type(r[2]) is int and 1 <= r[2] <= 2):
                seen.add(r[0])
                clean.append([r[0], r[1], r[2]])
        if seen == set(allowed):  # a partial list would lose cards - keep the old layout instead
            out[page] = clean
    return out
FX_CODES = ("", "USD", "EUR", "GBP", "LKR", "INR", "AED", "SAR", "QAR", "AUD", "CAD", "SGD", "JPY", "CNY", "MYR", "PKR",
            "BDT", "NZD", "CHF")
ALLOW_IDS = ("peek", "power", "remote")
CLOCK2_IDS = ("America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "Europe/London",
              "Europe/Berlin", "Asia/Dubai", "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney")  # powerful features: off until switched on, and the laptop enforces them
SETTINGS_DEFAULT = {"pages": list(PAGE_IDS), "hidden_pages": [], "tools": list(TOOL_IDS), "hidden_tools": [],
                    "hidden_cards": [], "grid": {}, "hidden_games": [], "weather": None, "units": "c", "look": "glass",
                    "reduce_motion": False, "clock2": "", "idle_home": 0, "dim_after": 0,
                    "auto_game": True, "batt_high": 0, "batt_low": 0, "accent": "blue", "fx_from": "", "fx_to": "",
                    "sites": [], "tp_lock": 60, "tp_pinch": True, "hol_lk": False, "hol_us": False,
                    "focus_on": False, "focus_apps": [], "focus_notifs": True, "update_check": True,
                    "allow": {k: False for k in ALLOW_IDS}}
BATT_HIGH_CHOICES = (0, 80, 85, 90, 95)  # "unplug the charger" reminder at this % (0 = off)
BATT_LOW_CHOICES = (0, 10, 15, 20, 25, 30)  # "plug in" warning at this % (0 = off)
TP_LOCK_CHOICES = (0, 30, 60, 120, 300)  # seconds without touching before the touchpad locks (0 = never)
IDLE_CHOICES = (0, 1, 2, 5, 10)        # minutes without a touch before going back to the first page (0 = never)
DIM_CHOICES = (0, 1, 2, 5, 10, 30)     # minutes without a touch before the screen dims (0 = never)


def _order(value, known):
    """A clean ordering of the known ids: unknown or repeated ids dropped, missing ones added at the end."""
    out = []
    for v in value if isinstance(value, list) else []:
        if v in known and v not in out:
            out.append(v)
    return out + [k for k in known if k not in out]


def _subset(value, known):
    return [v for v in known if isinstance(value, list) and v in value]


def _clean_sites(value):
    """Up to 8 web addresses to check (Today > Sites). Only http(s) addresses on the internet."""
    out = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()[:200]
        if not re.fullmatch(r"https?://[^\s/$.?#][^\s]*", url, re.I):
            continue
        name = str(item.get("name") or "").strip()[:40] or re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
        if url not in [o["url"] for o in out]:
            out.append({"name": name, "url": url})
    return out[:8]


def _choice(value, choices):
    return value if type(value) is int and value in choices else 0  # type check: True/False aren't numbers here


def clean_settings(raw):
    """Whatever the phone (or a hand-edited file) sends, keep only valid values; anything else falls back to default."""
    raw = raw if isinstance(raw, dict) else {}
    d = SETTINGS_DEFAULT
    games = raw.get("hidden_games")
    games = [g[:80] for g in games if isinstance(g, str) and g.strip()][:300] if isinstance(games, list) else []
    wx = raw.get("weather")
    try:
        wx = {"name": str(wx["name"])[:60], "country": str(wx.get("country") or "")[:60],
              "lat": float(wx["lat"]), "lon": float(wx["lon"])}
        if not (-90 <= wx["lat"] <= 90 and -180 <= wx["lon"] <= 180) or not wx["name"].strip():
            wx = None
    except Exception:
        wx = None
    allow = raw.get("allow") if isinstance(raw.get("allow"), dict) else {}
    return {"pages": _order(raw.get("pages"), PAGE_IDS),
            "hidden_pages": [p for p in _subset(raw.get("hidden_pages"), PAGE_IDS) if p != "tools"],  # Settings lives on Tools
            "tools": _order(raw.get("tools"), TOOL_IDS), "hidden_tools": _subset(raw.get("hidden_tools"), TOOL_IDS),
            "hidden_cards": _subset(raw.get("hidden_cards"), CARD_IDS), "grid": _clean_grid(raw.get("grid")), "hidden_games": sorted(set(games)),
            "weather": wx, "units": "f" if raw.get("units") == "f" else d["units"],
            "look": raw.get("look") if raw.get("look") in ("glass", "lite", "classic") else d["look"],
            "reduce_motion": raw.get("reduce_motion") is True,
            "clock2": raw.get("clock2") if raw.get("clock2") in CLOCK2_IDS else "",  # second clock in the top bar, "" = off
            "idle_home": _choice(raw.get("idle_home"), IDLE_CHOICES),
            "dim_after": _choice(raw.get("dim_after"), DIM_CHOICES),
            "auto_game": raw.get("auto_game") is not False,  # show Game mode when a game starts (on unless switched off)
            "batt_high": _choice(raw.get("batt_high"), BATT_HIGH_CHOICES),
            "batt_low": _choice(raw.get("batt_low"), BATT_LOW_CHOICES),
            "accent": raw.get("accent") if raw.get("accent") in ACCENTS else d["accent"],
            "fx_from": raw.get("fx_from") if raw.get("fx_from") in FX_CODES else "",
            "fx_to": raw.get("fx_to") if raw.get("fx_to") in FX_CODES else "",
            "sites": _clean_sites(raw.get("sites")),
            "tp_lock": raw["tp_lock"] if type(raw.get("tp_lock")) is int and raw["tp_lock"] in TP_LOCK_CHOICES else d["tp_lock"],
            "tp_pinch": raw.get("tp_pinch") is not False,
            "hol_lk": raw.get("hol_lk") is True, "hol_us": raw.get("hol_us") is True,  # public holidays on the calendar
            "focus_on": raw.get("focus_on") is True, "focus_notifs": raw.get("focus_notifs") is not False,
            "focus_apps": list(dict.fromkeys(a.strip().lower()[:80] for a in raw.get("focus_apps") if isinstance(a, str) and a.strip()))[:20]
                          if isinstance(raw.get("focus_apps"), list) else [],
            "volume_lock": raw.get("volume_lock") is True,   # put the volume back when Teams (cloud PC) raises it
            "update_check": raw.get("update_check") is not False,  # look for new versions once a day (only tells you)
            "allow": {k: allow.get(k) is True for k in ALLOW_IDS}}


def load_settings():
    try:
        return clean_settings(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return clean_settings({})
    except Exception as exc:
        log(f"[settings] settings.json unreadable ({exc.__class__.__name__}) - using defaults")
        return clean_settings({})


SETTINGS = load_settings()
WEATHER_WAKE = asyncio.Event()


def allowed(feature):
    return SETTINGS["allow"].get(feature, False)


async def api_settings_get(request):
    return web.json_response(SETTINGS)


async def api_settings_save(request):
    """Save from the phone. Peek, power and Remote mode can only be switched ON from USB or home Wi-Fi, never over Remote mode."""
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "Bad settings"}, status=400)
    # anything left out keeps its current value
    allow = {**SETTINGS["allow"], **(body["allow"] if isinstance(body.get("allow"), dict) else {})}
    new = clean_settings({**SETTINGS, **body, "allow": allow})
    if _local_port(request) == REMOTE_PORT:
        turned_on = [k for k in ALLOW_IDS if new["allow"][k] and not SETTINGS["allow"][k]]
        if turned_on:
            return web.json_response({"ok": False, "error": "Laptop access can only be switched on at home (USB or Wi-Fi)"},
                                     status=403)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(new, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, SETTINGS_FILE)  # all-or-nothing, so a crash can't leave a half-written file
    except Exception as exc:
        log(f"[settings] couldn't save: {exc}")
        return web.json_response({"ok": False, "error": "Couldn't save on the laptop"}, status=500)
    changes = [k for k in new if new[k] != SETTINGS[k]]
    weather_changed = new["weather"] != SETTINGS["weather"]
    if new["sites"] != SETTINGS["sites"] or (new["hol_lk"], new["hol_us"]) != (SETTINGS["hol_lk"], SETTINGS["hol_us"]):
        HOLIDAYS["key"] = None
        TODAY_WAKE.set()
    if (new["fx_from"], new["fx_to"]) != (SETTINGS["fx_from"], SETTINGS["fx_to"]):
        state["fx"] = None
        TODAY_WAKE.set()
    SETTINGS.clear()
    SETTINGS.update(new)
    _focus_save()  # app names for the Focus picker
    if weather_changed:
        state["weather"] = None
        WEATHER_WAKE.set()
    if changes:
        log(f"[settings] saved ({', '.join(changes)})"
            + (f" - laptop access: {', '.join(k for k in ALLOW_IDS if new['allow'][k]) or 'all off'}" if "allow" in changes else ""))
    return web.json_response({"ok": True, "settings": new})


async def api_geocode(request):
    """City search for the Weather setting (Open-Meteo geocoding, free, no key)."""
    q = request.query.get("q", "").strip()
    if not 2 <= len(q) <= 60:
        return web.json_response({"ok": False, "error": "Type at least 2 letters"}, status=400)
    try:
        async with ClientSession(timeout=ClientTimeout(total=8)) as http:
            async with http.get("https://geocoding-api.open-meteo.com/v1/search",
                                params={"name": q, "count": 6, "language": "en", "format": "json"}) as resp:
                data = await resp.json()
    except Exception as exc:
        log(f"[weather] city search failed ({exc.__class__.__name__})")
        return web.json_response({"ok": False, "error": "Couldn't search - is the laptop online?"}, status=502)
    out = [{"name": r.get("name", ""), "region": r.get("admin1") or "", "country": r.get("country") or "",
            "lat": r.get("latitude"), "lon": r.get("longitude")}
           for r in (data.get("results") or []) if r.get("latitude") is not None and r.get("longitude") is not None]
    return web.json_response({"ok": True, "results": out})


# ---------------------------------------------------------------- weather (Open-Meteo: free, no account or key)
# The city is picked in Settings > Weather on the phone (saved in settings.json).
# Older setups can still put "weather": {"name": ..., "lat": ..., "lon": ...} in shortcuts.json.
WMO = {0: ("Clear", "sun"), 1: ("Mostly clear", "sun"), 2: ("Partly cloudy", "part"), 3: ("Cloudy", "cloud"),
       45: ("Fog", "fog"), 48: ("Fog", "fog"), 51: ("Drizzle", "rain"), 53: ("Drizzle", "rain"), 55: ("Drizzle", "rain"),
       56: ("Drizzle", "rain"), 57: ("Drizzle", "rain"), 61: ("Light rain", "rain"), 63: ("Rain", "rain"),
       65: ("Heavy rain", "rain"), 66: ("Rain", "rain"), 67: ("Rain", "rain"), 80: ("Showers", "rain"),
       81: ("Showers", "rain"), 82: ("Heavy showers", "rain"), 95: ("Thunderstorm", "storm"),
       96: ("Thunderstorm", "storm"), 99: ("Thunderstorm", "storm")}


def weather_place():
    """The city to show weather for, or None if none has been picked yet."""
    if SETTINGS["weather"]:
        return dict(SETTINGS["weather"])
    try:
        cfg = json.loads(SHORTCUTS_FILE.read_text(encoding="utf-8")).get("weather") or {}
        return {"name": str(cfg.get("name") or "Weather"), "lat": float(cfg["lat"]), "lon": float(cfg["lon"])}
    except Exception:
        return None


async def _weather_wait(seconds):
    """Sleep, but wake up straight away when a new city is picked in Settings."""
    try:
        await asyncio.wait_for(WEATHER_WAKE.wait(), seconds)
    except asyncio.TimeoutError:
        pass
    WEATHER_WAKE.clear()


async def weather_loop():
    """Current weather + today's high/low/rain chance, refreshed every 15 minutes."""
    async with ClientSession(timeout=ClientTimeout(total=10)) as http:
        while True:
            place = weather_place()
            if place is None:  # no city yet - wait until one is picked in Settings
                state["weather"] = None
                await _weather_wait(3600)
                continue
            try:
                params = {"latitude": place["lat"], "longitude": place["lon"], "timezone": "auto", "forecast_days": 1,
                          "current": "temperature_2m,apparent_temperature,weather_code,is_day,relative_humidity_2m",
                          "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max"}
                async with http.get("https://api.open-meteo.com/v1/forecast", params=params) as resp:
                    data = await resp.json()
                cur, day = data["current"], data["daily"]
                text, icon = WMO.get(int(cur["weather_code"]), ("", "cloud"))
                if icon in ("sun", "part") and not cur.get("is_day", 1):
                    icon = "moon"
                if place != weather_place():  # city changed while this was loading - don't show the old one
                    continue
                state["weather"] = {"place": place["name"], "temp": round(cur["temperature_2m"]),
                                    "feels": round(cur["apparent_temperature"]), "humidity": cur.get("relative_humidity_2m"),
                                    "text": text, "icon": icon, "hi": round(day["temperature_2m_max"][0]),
                                    "lo": round(day["temperature_2m_min"][0]), "rain": day["precipitation_probability_max"][0],
                                    "at": time.time()}
                await _weather_wait(900)
            except Exception as exc:
                log(f"[weather] couldn't update ({exc.__class__.__name__}) - retrying in 2 min")
                await _weather_wait(120)


# ---------------------------------------------------------------- history graphs (tap a chip on the phone)
HISTORY = collections.deque(maxlen=360)  # one sample every 20 s = the last 2 hours, kept in memory only
HIST_FIELDS = ("t", "cpu", "ram", "gpu", "cpu_t", "gpu_t", "ping", "down", "up")


async def history_loop():
    while True:
        sysd, hw, net = state.get("system") or {}, state.get("hw") or {}, state.get("net") or {}
        def num(v):
            return round(v, 1) if isinstance(v, (int, float)) else None
        HISTORY.append([int(time.time()), num(sysd.get("cpu")), num(sysd.get("ram_pct")), num(hw.get("gpu_load")),
                        num(hw.get("cpu_temp")), num(hw.get("gpu_temp")), num(net.get("ms")),
                        num(sysd.get("down")), num(sysd.get("up"))])
        await asyncio.sleep(20)


async def api_history(_request):
    return web.json_response({"fields": HIST_FIELDS, "step": 20, "pts": list(HISTORY)})


# ---------------------------------------------------------------- Today page: calendar, to-do, currency, sites, releases
# Your own data stays on this laptop in calendar.json / todo.json (never uploaded - see .gitignore).
CAL_FILE, TODO_FILE, FX_FILE, TRAKT_CFG = HERE / "calendar.json", HERE / "todo.json", HERE / "fx.json", HERE / "trakt.json"
TODAY_WAKE = asyncio.Event()


def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_calendar():
    items = _read_json(CAL_FILE, {}).get("items", [])
    return sorted([i for i in items if isinstance(i, dict) and i.get("date")], key=lambda i: (i["date"], i.get("time") or ""))


def load_todo():
    return [t for t in _read_json(TODO_FILE, {}).get("items", []) if isinstance(t, dict) and t.get("text")]


state["calendar"] = load_calendar()
state["todo"] = load_todo()


async def api_calendar(request):
    """{"op":"add","date":"YYYY-MM-DD","kind":"leave|reminder","text":..,"time":"HH:MM"?} or {"op":"delete","id":..}"""
    try:
        body = await request.json()
        op = body.get("op")
    except Exception:
        return web.json_response({"ok": False, "error": "Bad request"}, status=400)
    items = load_calendar()
    if op == "add":
        date, kind = str(body.get("date") or ""), body.get("kind")
        t = str(body.get("time") or "")
        text = str(body.get("text") or "").strip()[:80]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or kind not in ("leave", "reminder"):
            return web.json_response({"ok": False, "error": "Pick a day and a type"}, status=400)
        if t and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
            return web.json_response({"ok": False, "error": "Time looks wrong"}, status=400)
        if kind == "reminder" and not text:
            return web.json_response({"ok": False, "error": "Type what to remind you about"}, status=400)
        if len(items) >= 500:
            return web.json_response({"ok": False, "error": "Calendar is full - delete some old items"}, status=400)
        items.append({"id": secrets.token_hex(4), "date": date, "kind": kind, "text": text or "Leave", "time": t if kind == "reminder" else ""})
    elif op == "delete":
        items = [i for i in items if i.get("id") != body.get("id")]
    else:
        return web.json_response({"ok": False, "error": "Unknown action"}, status=400)
    _write_json(CAL_FILE, {"items": items})
    state["calendar"] = load_calendar()
    return web.json_response({"ok": True})


async def api_todo(request):
    """{"op":"add","text":..} | {"op":"toggle","id":..} | {"op":"delete","id":..} | {"op":"clear_done"}"""
    try:
        body = await request.json()
        op = body.get("op")
    except Exception:
        return web.json_response({"ok": False, "error": "Bad request"}, status=400)
    items = load_todo()
    if op == "add":
        text = str(body.get("text") or "").strip()[:120]
        if not text:
            return web.json_response({"ok": False, "error": "Type something first"}, status=400)
        if len(items) >= 100:
            return web.json_response({"ok": False, "error": "List is full - clear done items"}, status=400)
        items.append({"id": secrets.token_hex(4), "text": text, "done": False, "at": int(time.time())})
    elif op == "toggle":
        for t in items:
            if t.get("id") == body.get("id"):
                t["done"] = not t.get("done")
    elif op == "delete":
        items = [t for t in items if t.get("id") != body.get("id")]
    elif op == "clear_done":
        items = [t for t in items if not t.get("done")]
    else:
        return web.json_response({"ok": False, "error": "Unknown action"}, status=400)
    _write_json(TODO_FILE, {"items": items})
    state["todo"] = load_todo()
    return web.json_response({"ok": True})


async def _fx_update(http):
    """Daily rate from ExchangeRate-API's free open endpoint (no key; they ask for a credit link - shown on the card)."""
    a, b = SETTINGS["fx_from"], SETTINGS["fx_to"]
    if not a or not b or a == b:
        state["fx"] = None
        return
    async with http.get(f"https://open.er-api.com/v6/latest/{a}") as resp:
        data = await resp.json(content_type=None)
    if data.get("result") != "success" or b not in (data.get("rates") or {}):
        raise RuntimeError(str(data.get("error-type") or "no rate")[:60])
    rate = float(data["rates"][b])
    hist = _read_json(FX_FILE, {})
    key = f"{a}-{b}"
    days = hist.get(key, {})
    days[time.strftime("%Y-%m-%d")] = rate
    days = dict(sorted(days.items())[-30:])  # last 30 days, one value per day
    hist[key] = days
    _write_json(FX_FILE, hist)
    vals = list(days.values())
    state["fx"] = {"from": a, "to": b, "rate": rate, "prev": vals[-2] if len(vals) > 1 else None, "hist": vals,
                   "at": time.time()}


async def _site_check(http, site):
    t0 = time.monotonic()
    try:
        async with http.get(site["url"], allow_redirects=True, timeout=ClientTimeout(total=10),
                            headers={"User-Agent": "the-deskboard status check"}) as resp:
            await resp.content.read(1024)
            ok = resp.status < 400
            return {**site, "up": ok, "code": resp.status, "ms": round((time.monotonic() - t0) * 1000)}
    except Exception as exc:
        return {**site, "up": False, "code": None, "ms": None, "why": exc.__class__.__name__}


# ---- public holidays (Sri Lanka, US) from the "holidays" package - works offline, no account or key.
# Sri Lanka's dates are set by the government each year; the package adds a new year once it's announced
# (update it with: python -m pip install -U holidays).
HOLIDAYS = {"key": None}


def refresh_holidays():
    want = [cc for cc, on in (("LK", SETTINGS["hol_lk"]), ("US", SETTINGS["hol_us"])) if on]
    key = (tuple(want), time.strftime("%Y-%m-%d"))
    if HOLIDAYS["key"] == key:
        return
    HOLIDAYS["key"] = key
    if not want:
        state["holidays"] = {"ok": True, "items": [], "missing": []}
        return
    try:
        import holidays as hol_pkg
    except ImportError:
        state["holidays"] = {"ok": False, "error": "Restart the dashboard with Start Dashboard.bat once to install holidays"}
        return
    year = int(time.strftime("%Y"))
    items, missing = [], []
    for cc in want:
        for y in (year, year + 1):
            try:
                cal = hol_pkg.country_holidays(cc, years=y, language="en_US")
                dates = sorted(cal.items())
            except Exception:
                dates = []
            if not dates:
                missing.append(f"{cc} {y}")
            for d, name in dates:
                items.append({"date": d.isoformat(), "cc": cc, "name": str(name)})
    items.sort(key=lambda i: (i["date"], i["cc"]))
    state["holidays"] = {"ok": True, "items": items, "missing": missing}


# ---- daily backup of your calendar, to-dos and settings (they're never uploaded to GitHub, so this is the copy)
def backup_dir():
    od = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
    if od and os.path.isdir(od):
        return Path(od) / "DeskBoard backups"
    return HERE / "_backups" / "data"


def backup_data():
    folder = backup_dir()
    stamp = time.strftime("%Y-%m-%d")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        done = 0
        for f in (CAL_FILE, TODO_FILE, SETTINGS_FILE):
            if f.exists():
                shutil.copy2(f, folder / f"{f.stem}-{stamp}{f.suffix}")
                done += 1
        keep = {}
        for f in sorted(folder.glob("*.json")):  # keep the newest 14 days of each file
            m = re.fullmatch(r"(.+)-(\d{4}-\d{2}-\d{2})\.json", f.name)
            if m:
                keep.setdefault(m.group(1), []).append(f)
        for files in keep.values():
            for f in files[:-14]:
                f.unlink(missing_ok=True)
        if done:
            log(f"[backup] calendar, to-dos and settings copied to {folder}")
    except Exception as exc:
        log(f"[backup] couldn't back up ({exc.__class__.__name__}: {exc})")


async def today_loop():
    """Sites every 2 minutes, currency every 6 hours, holidays + backup once a day. Settings changes act at once."""
    async with ClientSession(timeout=ClientTimeout(total=12)) as http:
        last_fx = 0.0
        last_backup = ""
        while True:
            refresh_holidays()
            if last_backup != time.strftime("%Y-%m-%d"):
                last_backup = time.strftime("%Y-%m-%d")
                await asyncio.get_running_loop().run_in_executor(None, backup_data)
            sites = SETTINGS["sites"]
            if sites:
                res = await asyncio.gather(*[_site_check(http, s) for s in sites])
                was = {s["url"]: s.get("up") for s in (state.get("sites") or [])}
                for r in res:
                    if was.get(r["url"]) is not None and was[r["url"]] != r["up"]:
                        log(f"[sites] {r['name']} is {'back up' if r['up'] else 'DOWN'}")
                state["sites"] = [{**r, "at": int(time.time())} for r in res]
            else:
                state["sites"] = []
            want = (SETTINGS["fx_from"], SETTINGS["fx_to"])
            if want[0] and want[1] and (time.time() - last_fx > 6 * 3600 or not state.get("fx")
                                        or (state["fx"]["from"], state["fx"]["to"]) != want):
                try:
                    await _fx_update(http)
                    last_fx = time.time()
                except Exception as exc:
                    log(f"[fx] couldn't update ({exc.__class__.__name__}: {str(exc)[:80]})")
            elif not want[0] or not want[1]:
                state["fx"] = None
            try:
                await asyncio.wait_for(TODAY_WAKE.wait(), 120)
            except asyncio.TimeoutError:
                pass
            TODAY_WAKE.clear()


async def api_github_sites(_request):
    """Your GitHub repos that have a website (GitHub Pages or a homepage link), to add to Sites in one tap."""
    token = gh_token()
    if not token:
        return web.json_response({"ok": False, "error": "Connect GitHub first (127.0.0.1:8765/github on the laptop)"}, status=400)
    try:
        async with HTTP["session"].get("https://api.github.com/user/repos", params={"per_page": 100, "sort": "pushed"},
                                       headers={"Authorization": f"Bearer {token}", "User-Agent": "the-deskboard",
                                                "Accept": "application/vnd.github+json"}) as resp:
            repos = await resp.json(content_type=None)
        if resp.status != 200 or not isinstance(repos, list):
            raise RuntimeError(f"GitHub said {resp.status}")
    except Exception as exc:
        log(f"[sites] couldn't list GitHub repos: {exc}")
        return web.json_response({"ok": False, "error": "Couldn't read your GitHub repos"}, status=502)
    out = []
    for r in repos:
        login = ((r.get("owner") or {}).get("login") or "").lower()
        if r.get("homepage"):
            url = r["homepage"] if r["homepage"].startswith("http") else "https://" + r["homepage"]
            out.append({"name": r["name"], "url": url})
        elif r.get("has_pages"):
            url = f"https://{login}.github.io/" if r["name"].lower() == f"{login}.github.io" else f"https://{login}.github.io/{r['name']}/"
            out.append({"name": r["name"], "url": url})
    return web.json_response({"ok": True, "sites": out[:30]})


# ---- Releases: next episodes of the shows you follow, through Trakt (Hobi syncs your list to Trakt).
# Reads your PUBLIC Trakt profile with an API key only - it doesn't log in as you, so it doesn't use up the
# one app connection free Trakt accounts get (that one stays with Hobi).
TRAKT_WAKE = asyncio.Event()


def trakt_cfg():
    c = _read_json(TRAKT_CFG, {})
    return (str(c.get("user") or "").strip(), str(c.get("client_id") or "").strip())


async def _trakt_get(http, path, cid, params=None):
    async with http.get("https://api.trakt.tv" + path, params=params or {},
                        headers={"trakt-api-version": "2", "trakt-api-key": cid, "Content-Type": "application/json",
                                 "User-Agent": "the-deskboard"}) as resp:
        if resp.status == 204:
            return None
        if resp.status in (401, 403):
            raise PermissionError(resp.status)
        if resp.status == 404:
            raise LookupError("not found")
        resp.raise_for_status()
        return await resp.json(content_type=None)


TRAKT_DAYS = 30
POSTERS = {}  # trakt show id -> poster URL Trakt gave us (the phone may only ask for these, so it's not an open proxy)
POSTER_DIR = HERE / "posters"


async def _trakt_pages(http, path, cid, params):
    """Every page of a paginated Trakt list (watchlist has 250 per page)."""
    out, page = [], 1
    while page <= 20:
        chunk = await _trakt_get(http, path, cid, dict(params, limit=250, page=page)) or []
        out += chunk
        if len(chunk) < 250:
            break
        page += 1
    return out


def _clean_text(t, n):
    t = re.sub(r"\s+", " ", str(t or "")).strip()
    return t if len(t) <= n else t[:n - 1].rsplit(" ", 1)[0] + "\u2026"


async def trakt_loop():
    """Upcoming episodes of every show you watch or have on your watchlist.
    One Trakt calendar call covers every show airing in the next 30 days; we keep the ones that are yours.
    That's about 7 calls per refresh however long your watchlist is (it used to be one call per show)."""
    async with ClientSession(timeout=ClientTimeout(total=40)) as http:
        while True:
            user, cid = trakt_cfg()
            if not user or not cid:
                state["releases"] = {"ok": False, "setup": True}
                wait = 3600
            else:
                try:
                    # The API wants the profile "slug" (mohamed-azri-x), not the username (mohamed_azri_x):
                    # with the username it quietly returns empty lists.
                    u = urllib.parse.quote(re.sub(r"[^a-z0-9]+", "-", user.lower()).strip("-"))
                    watched = await _trakt_pages(http, f"/users/{u}/watched/shows", cid, {"extended": "noseasons"})
                    watch = await _trakt_pages(http, f"/users/{u}/watchlist/shows", cid, {})
                    recent_cut = time.time() - 200 * 86400  # "watching" = watched something in the last ~6 months
                    mine = {}
                    for w in watch:
                        mine[w["show"]["ids"]["trakt"]] = "watchlist"
                    for w in watched:
                        seen = calendar_utc(w.get("last_watched_at") or "") or 0
                        if seen >= recent_cut:
                            mine[w["show"]["ids"]["trakt"]] = "watching"
                        else:
                            mine.setdefault(w["show"]["ids"]["trakt"], "watched")
                    start = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))  # include today's in every time zone
                    cal = await _trakt_get(http, f"/calendars/all/shows/{start}/{TRAKT_DAYS + 1}", cid,
                                           {"extended": "full,images"}) or []
                    items, now = [], time.time()
                    for c in cal:
                        show, ep = c.get("show") or {}, c.get("episode") or {}
                        sid = (show.get("ids") or {}).get("trakt")
                        kind = mine.get(sid)
                        at = calendar_utc(c.get("first_aired") or "")
                        if not kind or kind == "watched" or not at or at < now - 86400 or at > now + TRAKT_DAYS * 86400:
                            continue  # "watched" = finished long ago; only shows you're on or plan to watch
                        poster = ((show.get("images") or {}).get("poster") or [None])[0]
                        if poster:
                            POSTERS[sid] = "https://" + poster.split("://", 1)[-1]
                        title = ep.get("title") or ""
                        if re.fullmatch(r"Episode \d+", title):
                            title = ""  # placeholder title - not worth showing
                        items.append({"id": sid, "show": _clean_text(show.get("title"), 80), "s": ep.get("season"),
                                      "e": ep.get("number"), "title": _clean_text(title, 90), "at": at, "kind": kind,
                                      "poster": bool(poster), "net": _clean_text(show.get("network"), 30),
                                      "about": _clean_text(ep.get("overview") or show.get("overview"), 420),
                                      "ep_about": bool(ep.get("overview")), "slug": (show.get("ids") or {}).get("slug") or ""})
                    items.sort(key=lambda i: (i["at"], i["kind"] != "watching", i["show"]))
                    state["releases"] = {"ok": True, "items": items[:60], "total": len(items),
                                         "shows": len([k for k in mine.values() if k != "watched"]), "at": time.time()}
                    wait = 3 * 3600
                except PermissionError:
                    state["releases"] = {"ok": False, "error": "Trakt said no - is your profile public and the Client ID right?"}
                    log("[releases] Trakt refused (profile private or wrong Client ID)")
                    wait = 3600
                except LookupError:
                    state["releases"] = {"ok": False, "error": "Trakt doesn't know that username"}
                    wait = 3600
                except Exception as exc:
                    log(f"[releases] couldn't update ({exc.__class__.__name__}: {str(exc)[:80]})")
                    wait = 600
            try:
                await asyncio.wait_for(TRAKT_WAKE.wait(), wait)
            except asyncio.TimeoutError:
                pass
            TRAKT_WAKE.clear()


async def api_poster(request):
    """Show posters for the Releases card, fetched once from Trakt and kept in the posters folder."""
    try:
        sid = int(request.match_info["sid"])
    except ValueError:
        raise web.HTTPNotFound()
    path = POSTER_DIR / f"{sid}.img"
    if not path.exists():
        url = POSTERS.get(sid)
        if not url or not url.startswith("https://media.trakt.tv/"):
            raise web.HTTPNotFound()
        try:
            async with ClientSession(timeout=ClientTimeout(total=15)) as http:
                async with http.get(url, headers={"User-Agent": "the-deskboard"}) as resp:
                    resp.raise_for_status()
                    data = await resp.read()
            if len(data) > 2_000_000:
                raise ValueError("too big")
            POSTER_DIR.mkdir(exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
        except Exception:
            raise web.HTTPNotFound()
    head = path.read_bytes()[:12]
    ctype = "image/webp" if head[8:12] == b"WEBP" else "image/png" if head[:4] == b"\x89PNG" else "image/jpeg"
    return web.FileResponse(path, headers={"Content-Type": ctype, "Cache-Control": "private, max-age=2592000"})


def calendar_utc(iso):
    """'2026-12-02T15:00:00.000Z' -> epoch seconds."""
    try:
        import calendar as _cal
        return _cal.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return None


TRAKT_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Connect Trakt</title>
<style>body{font-family:system-ui,Segoe UI,sans-serif;background:#0b0d12;color:#e8ebf2;max-width:700px;margin:40px auto;padding:0 20px;line-height:1.55}
h1{font-size:24px}ol li{margin:8px 0}code{background:#1c2130;padding:2px 6px;border-radius:5px}a{color:#7aa8ff}
input{width:100%;padding:11px;border-radius:9px;border:1px solid #333a4d;background:#151922;color:#fff;font-size:15px;margin:6px 0 12px}
button{background:#ed1c24;color:#fff;border:0;border-radius:999px;padding:11px 22px;font-weight:700;font-size:15px;cursor:pointer}
.dim{color:#8a92a6}</style></head><body>
<h1>Releases: connect Trakt</h1>
<p class="dim">Status: <b>{status}</b></p>
<p>The Releases card shows the next episodes of the shows you follow. If you use <b>Hobi</b>, turn on its <b>Trakt sync</b>
so your list is on Trakt too.</p>
<ol>
<li>On <a href="https://app.trakt.tv/settings/account" target="_blank">Trakt › Settings › Account</a>, turn off <b>Private Account</b> so the dashboard can read your list
(anyone could then see what you watch on Trakt).</li>
<li>Open <a href="https://developer.trakt.tv/apps/new" target="_blank">developer.trakt.tv/apps/new</a> (sign in at the top). Name: <code>The DeskBoard</code>,
type <b>Development</b>, redirect URI: <code>urn:ietf:wg:oauth:2.0:oob</code>. Click <b>Create app</b>.</li>
<li>Copy the <b>Client ID</b> and paste it below with your Trakt username. The dashboard never logs in as you,
so Hobi keeps your one free app connection.</li>
</ol>
<form method="post" action="/trakt/setup">
<label>Trakt username</label><input name="user" value="{user}" placeholder="your-trakt-name" autocomplete="off" required>
<label>Client ID</label><input name="client_id" type="password" placeholder="from your app's Credentials" autocomplete="off" required>
<button type="submit">Save</button></form>
</body></html>"""


async def trakt_page(_request):
    r = state.get("releases") or {}
    user, cid = trakt_cfg()
    status = ("connected - " + str(r.get("shows", 0)) + " shows followed" if r.get("ok")
              else r.get("error") or ("not connected" if not cid else "checking..."))
    return web.Response(text=TRAKT_PAGE.replace("{status}", html.escape(status)).replace("{user}", html.escape(user)),
                        content_type="text/html")


async def trakt_setup(request):
    form = await request.post()
    user, cid = (form.get("user") or "").strip(), (form.get("client_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", user) or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", cid):
        return web.Response(text=DONE_PAGE.replace("{title}", "That doesn't look right")
                            .replace("{msg}", "The username is your Trakt name; the Client ID is the long code on your Trakt app's page. Go back and try again."),
                            content_type="text/html")
    _write_json(TRAKT_CFG, {"user": user, "client_id": cid})
    state["releases"] = {"ok": False, "setup": False}
    TRAKT_WAKE.set()
    log(f"[releases] Trakt saved for {user}")
    return web.Response(text=DONE_PAGE.replace("{title}", "Trakt connected")
                        .replace("{msg}", "Releases appear on the Today page within a minute. You can close this tab."),
                        content_type="text/html")


async def api_releases_refresh(_request):
    TRAKT_WAKE.set()
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- GitHub card (contributions, streak, recent repos)
# One-time setup: open http://127.0.0.1:8765/github on the laptop and paste a read-only token.
# The token stays in github.json on this laptop (never sent to the phone, never uploaded - see .gitignore).
GITHUB_CFG = HERE / "github.json"
GH_QUERY = """query { viewer { login
  contributionsCollection { contributionCalendar { totalContributions weeks { contributionDays { date contributionCount } } } }
  repositories(first: 6, orderBy: {field: PUSHED_AT, direction: DESC}, ownerAffiliations: OWNER) {
    nodes { name isPrivate pushedAt primaryLanguage { name color } } } } }"""


def gh_token():
    try:
        return (json.loads(GITHUB_CFG.read_text(encoding="utf-8")).get("token") or "").strip()
    except Exception:
        return ""


def _gh_summary(viewer):
    cal = viewer["contributionsCollection"]["contributionCalendar"]
    days = [d for w in cal["weeks"] for d in w["contributionDays"]]
    days.sort(key=lambda d: d["date"])
    today = time.strftime("%Y-%m-%d")
    days = [d for d in days if d["date"] <= today]
    counts = [d["contributionCount"] for d in days]
    # current streak: today counts if you've pushed, otherwise it can still continue from yesterday
    streak, i = 0, len(counts) - 1
    if i >= 0 and counts[i] == 0:
        i -= 1
    while i >= 0 and counts[i] > 0:
        streak += 1
        i -= 1
    best = run = 0
    for c in counts:
        run = run + 1 if c > 0 else 0
        best = max(best, run)
    repos = [{"name": r["name"], "private": r["isPrivate"], "pushed": r["pushedAt"],
              "lang": (r.get("primaryLanguage") or {}).get("name"), "color": (r.get("primaryLanguage") or {}).get("color")}
             for r in ((viewer.get("repositories") or {}).get("nodes") or []) if r]
    return {"ok": True, "login": viewer["login"], "year": cal["totalContributions"], "streak": streak, "best": best,
            "week": sum(counts[-7:]), "today": counts[-1] if counts else 0,
            "days": [[d["date"], d["contributionCount"]] for d in days[-182:]],  # last 26 weeks for the heatmap
            "repos": repos, "at": time.time()}


async def github_loop():
    """Refresh every 15 minutes (one small request). Nothing happens until a token is saved."""
    async with ClientSession(timeout=ClientTimeout(total=15)) as http:
        while True:
            token = gh_token()
            if not token:
                state["github"] = {"ok": False, "setup": True}
                await asyncio.sleep(30)
                continue
            try:
                async with http.post("https://api.github.com/graphql", json={"query": GH_QUERY},
                                     headers={"Authorization": f"Bearer {token}", "User-Agent": "the-deskboard"}) as resp:
                    data = await resp.json(content_type=None)
                if resp.status == 401:
                    state["github"] = {"ok": False, "error": "Token expired or wrong - open 127.0.0.1:8765/github on the laptop"}
                    log("[github] token rejected (401)")
                    await asyncio.sleep(300)
                    continue
                viewer = (data.get("data") or {}).get("viewer")
                if not viewer:
                    raise RuntimeError(str(data.get("errors") or data)[:150])
                if data.get("errors"):  # partial answer (e.g. one repo hidden) - show what we got
                    log(f"[github] some details weren't allowed: {str(data['errors'])[:120]}")
                state["github"] = _gh_summary(viewer)
                GH_WAKE.clear()
                try:
                    await asyncio.wait_for(GH_WAKE.wait(), 900)
                except asyncio.TimeoutError:
                    pass
            except Exception as exc:
                log(f"[github] couldn't update ({exc.__class__.__name__}: {str(exc)[:120]}) - retrying in 2 min")
                await asyncio.sleep(120)


GH_WAKE = asyncio.Event()

GH_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Connect GitHub</title>
<style>body{font-family:system-ui,Segoe UI,sans-serif;background:#0b0d12;color:#e8ebf2;max-width:680px;margin:40px auto;padding:0 20px;line-height:1.55}
h1{font-size:24px}ol li{margin:8px 0}code{background:#1c2130;padding:2px 6px;border-radius:5px}
input{width:100%;padding:11px;border-radius:9px;border:1px solid #333a4d;background:#151922;color:#fff;font-size:15px;margin:8px 0}
button{background:#2ea043;color:#fff;border:0;border-radius:999px;padding:11px 22px;font-weight:700;font-size:15px;cursor:pointer}
.dim{color:#8a92a6}</style></head><body>
<h1>Connect GitHub to The DeskBoard</h1>
<p class="dim">Status: <b>{status}</b></p>
<ol>
<li>Open <a style="color:#7aa8ff" href="https://github.com/settings/personal-access-tokens/new" target="_blank">github.com/settings/personal-access-tokens/new</a> (fine-grained token).</li>
<li>Token name: <code>The DeskBoard</code>. Expiration: <b>90 days</b> (or Custom, up to a year).</li>
<li>Repository access: <b>All repositories</b>. Under Permissions click <b>Add permissions</b> and tick only <b>Metadata</b> (Read-only). It can't change anything.</li>
<li>Click <b>Generate token</b>, copy it, and paste it below. It's saved only on this laptop.</li>
</ol>
<form method="post" action="/github/setup"><input name="token" type="password" placeholder="github_pat_..." autocomplete="off" required>
<button type="submit">Save</button></form>
</body></html>"""


async def github_page(_request):
    g = state.get("github") or {}
    status = (f"connected as {g['login']}" if g.get("ok") else g.get("error") or ("not connected" if not gh_token() else "checking..."))
    return web.Response(text=GH_PAGE.replace("{status}", status), content_type="text/html")


async def github_setup(request):
    form = await request.post()
    token = (form.get("token") or "").strip()
    if not re.fullmatch(r"(github_pat_|ghp_)[A-Za-z0-9_]{20,255}", token):
        return web.Response(text=DONE_PAGE.replace("{title}", "That doesn't look like a GitHub token")
                            .replace("{msg}", "It starts with github_pat_. Go back and paste it again."), content_type="text/html")
    GITHUB_CFG.write_text(json.dumps({"token": token}), encoding="utf-8")
    state["github"] = {"ok": False, "setup": False}
    GH_WAKE.set()
    log("[github] token saved")
    return web.Response(text=DONE_PAGE.replace("{title}", "GitHub connected")
                        .replace("{msg}", "Your phone shows it in Tools &rarr; GitHub within a few seconds. You can close this tab."),
                        content_type="text/html")


async def api_github_refresh(_request):
    GH_WAKE.set()
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- Spotify (like, playlists, shuffle, repeat)
# Uses the Spotify Web API with PKCE login (no client secret). Needs Spotify Premium (Student counts).
# One-time setup: open http://127.0.0.1:8765/spotify on the laptop and follow the steps.
SPOTIFY_CFG = HERE / "spotify.json"           # {"client_id": "..."}
SPOTIFY_TOKEN = HERE / "spotify_token.json"   # login token - keep private, never share this file
SPOTIFY_REDIRECT = f"http://127.0.0.1:{PORT}/spotify/callback"
SPOTIFY_SCOPES = ("user-library-read user-library-modify playlist-read-private playlist-read-collaborative "
                  "playlist-modify-public playlist-modify-private user-read-playback-state "
                  "user-modify-playback-state user-read-currently-playing")
API = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"
AUTH_URL = "https://accounts.spotify.com/authorize"
sp = {"client_id": None, "access": None, "refresh": None, "expires": 0.0, "verifier": None, "state": None,
      "me": None, "uri": None, "liked": None, "shuffle": None, "repeat": None, "last_player": 0.0,
      "dirty": True, "playlists": None, "playlists_at": 0.0}
HTTP = {"session": None}


def sp_status():
    if not sp["client_id"]:
        return "not set up"
    if not sp["refresh"]:
        return "login needed"
    return "ok"


def sp_load():
    try:
        sp["client_id"] = json.loads(SPOTIFY_CFG.read_text(encoding="utf-8")).get("client_id", "").strip() or None
    except Exception:
        sp["client_id"] = None
    try:
        tok = json.loads(SPOTIFY_TOKEN.read_text(encoding="utf-8"))
        sp["refresh"] = tok.get("refresh_token")
    except Exception:
        sp["refresh"] = None


def _sp_save_token(data):
    if data.get("refresh_token"):
        sp["refresh"] = data["refresh_token"]
    sp["access"] = data.get("access_token")
    sp["expires"] = time.time() + int(data.get("expires_in", 3600)) - 60
    SPOTIFY_TOKEN.write_text(json.dumps({"refresh_token": sp["refresh"]}), encoding="utf-8")


async def _sp_token_request(form):
    async with HTTP["session"].post(TOKEN_URL, data=form) as resp:
        data = await resp.json(content_type=None)
        if resp.status != 200:
            raise RuntimeError(data.get("error_description") or data.get("error") or f"HTTP {resp.status}")
        return data


async def sp_access():
    if sp["access"] and time.time() < sp["expires"]:
        return sp["access"]
    if not (sp["client_id"] and sp["refresh"]):
        return None
    try:
        data = await _sp_token_request({"grant_type": "refresh_token", "refresh_token": sp["refresh"],
                                        "client_id": sp["client_id"]})
        _sp_save_token(data)
        return sp["access"]
    except Exception as exc:
        log(f"[spotify] login expired ({exc}) - open http://127.0.0.1:{PORT}/spotify on the laptop to log in again")
        sp["refresh"] = sp["access"] = None
        return None


async def sp_api(method, path, params=None, body=None):
    """Call the Web API. Returns (status, json-or-None)."""
    for attempt in (1, 2):
        token = await sp_access()
        if not token:
            return 401, None
        async with HTTP["session"].request(method, API + path, params=params, json=body,
                                           headers={"Authorization": f"Bearer {token}"}) as resp:
            if resp.status == 401 and attempt == 1:
                sp["access"] = None  # token rejected - refresh and retry once
                continue
            if resp.status == 429:
                log(f"[spotify] rate limited on {path} - backing off")
                return 429, None
            text = await resp.text()
            try:
                data = json.loads(text) if text else None
            except ValueError:
                data = None
            return resp.status, data
    return 401, None


async def sp_refresh_player():
    status, data = await sp_api("GET", "/me/player")
    sp["last_player"], sp["dirty"] = time.monotonic(), False
    if status == 204 or not data:
        return  # nothing playing on any Spotify device
    if status != 200:
        return
    item = data.get("item") or {}
    sp["shuffle"], sp["repeat"] = data.get("shuffle_state"), data.get("repeat_state")
    uri = item.get("uri")
    if uri and uri != sp["uri"]:
        sp["uri"], sp["liked"] = uri, None
        st, res = await sp_api("GET", "/me/library/contains", params={"uris": uri})
        if st == 200 and isinstance(res, list) and res:
            sp["liked"] = bool(res[0])


async def spotify_loop():
    sp_load()
    last_title = None
    fails, first_fail = 0, None  # internet down: wait longer each time and log once, not every 12 s
    while True:
        state["spotify"] = {"status": sp_status(), "liked": sp["liked"], "shuffle": sp["shuffle"], "repeat": sp["repeat"]}
        try:
            if sp_status() == "ok":
                media = state.get("media") or {}
                title = (media.get("app"), media.get("title"))
                # ask Spotify only when the song changes, after a button press, or every 30 s (keeps API use low)
                if title != last_title or sp["dirty"] or time.monotonic() - sp["last_player"] > 30:
                    last_title = title
                    await sp_refresh_player()
            if fails:
                log(f"[spotify] reachable again (was down for {round((time.monotonic() - first_fail) / 60, 1)} min, {fails} tries)")
                fails, first_fail = 0, None
        except Exception as exc:
            fails += 1
            if fails == 1:
                first_fail = time.monotonic()
                log(f"[spotify] can't reach Spotify ({type(exc).__name__}: {str(exc)[:90]}) - retrying quietly")
            await asyncio.sleep(min(10 * 2 ** (fails - 1), 300))  # 10 s, 20 s, 40 s ... up to 5 min
        await asyncio.sleep(2)


# ---- one-time setup + login pages (open on the laptop: http://127.0.0.1:8765/spotify)
SETUP_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Connect Spotify</title>
<style>body{font-family:system-ui,Segoe UI,sans-serif;background:#0b0d12;color:#e8ebf2;max-width:680px;margin:40px auto;padding:0 20px;line-height:1.55}
h1{font-size:24px}ol li{margin:8px 0}code{background:#1c2130;padding:2px 6px;border-radius:5px;user-select:all}
input{width:100%;padding:11px;border-radius:9px;border:1px solid #333a4d;background:#151922;color:#fff;font-size:15px;margin:8px 0}
button,a.b{display:inline-block;background:#1db954;color:#000;border:0;border-radius:999px;padding:11px 22px;font-weight:700;font-size:15px;text-decoration:none;cursor:pointer}
.ok{color:#4fd69c}.dim{color:#8a92a6}</style></head><body>
<h1>Connect Spotify to The DeskBoard</h1>
<p class="dim">Status: <b>{status}</b></p>
<ol>
<li>Open <a style="color:#7aa8ff" href="https://developer.spotify.com/dashboard" target="_blank">developer.spotify.com/dashboard</a> and log in with your Spotify account.</li>
<li>Click <b>Create app</b>. Name: <code>The DeskBoard</code>. Description: <code>Personal desk screen</code>.</li>
<li>Redirect URI - paste exactly: <code>{redirect}</code> and click <b>Add</b>.</li>
<li>Under "Which API/SDKs", tick <b>Web API</b>. Accept the terms and <b>Save</b>.</li>
<li>Open the app's <b>Settings</b>, copy the <b>Client ID</b>, and paste it below.</li>
</ol>
<form method="post" action="/spotify/setup"><input name="client_id" placeholder="Client ID" value="{client_id}" autocomplete="off" required>
<button type="submit">Save &amp; log in to Spotify</button></form>
</body></html>"""

DONE_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Spotify connected</title></head>
<body style="font-family:system-ui,sans-serif;background:#0b0d12;color:#e8ebf2;text-align:center;padding-top:80px">
<h1 style="color:#4fd69c">{title}</h1><p style="color:#8a92a6">{msg}</p></body></html>"""


async def spotify_page(_request):
    html = (SETUP_PAGE.replace("{status}", sp_status()).replace("{redirect}", SPOTIFY_REDIRECT)
            .replace("{client_id}", sp["client_id"] or ""))
    return web.Response(text=html, content_type="text/html")


async def spotify_setup(request):
    form = await request.post()
    cid = (form.get("client_id") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", cid):
        return web.Response(text=DONE_PAGE.replace("{title}", "That doesn't look like a Client ID")
                            .replace("{msg}", "It should be 32 letters/numbers. Go back and paste it again."),
                            content_type="text/html")
    SPOTIFY_CFG.write_text(json.dumps({"client_id": cid}), encoding="utf-8")
    sp["client_id"] = cid
    raise web.HTTPFound("/spotify/login")


async def spotify_login(_request):
    import base64, hashlib
    if not sp["client_id"]:
        raise web.HTTPFound("/spotify")
    sp["verifier"] = secrets.token_urlsafe(64)[:96]
    sp["state"] = secrets.token_urlsafe(16)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(sp["verifier"].encode()).digest()).rstrip(b"=").decode()
    from urllib.parse import urlencode
    query = urlencode({"client_id": sp["client_id"], "response_type": "code", "redirect_uri": SPOTIFY_REDIRECT,
                       "code_challenge_method": "S256", "code_challenge": challenge,
                       "scope": SPOTIFY_SCOPES, "state": sp["state"]})
    raise web.HTTPFound(AUTH_URL + "?" + query)


async def spotify_callback(request):
    q = request.query
    if q.get("error") or q.get("state") != sp["state"] or not q.get("code"):
        msg = q.get("error") or "the login didn't match - please try again"
        return web.Response(text=DONE_PAGE.replace("{title}", "Spotify login failed").replace("{msg}", msg),
                            content_type="text/html")
    try:
        data = await _sp_token_request({"grant_type": "authorization_code", "code": q["code"],
                                        "redirect_uri": SPOTIFY_REDIRECT, "client_id": sp["client_id"],
                                        "code_verifier": sp["verifier"]})
        _sp_save_token(data)
        sp["dirty"], sp["playlists"] = True, None
        log("[spotify] connected")
        return web.Response(text=DONE_PAGE.replace("{title}", "Spotify connected ✔")
                            .replace("{msg}", "You can close this tab. The heart, playlists, shuffle and repeat buttons are now live on your phone."),
                            content_type="text/html")
    except Exception as exc:
        log(f"[spotify] login failed: {exc}")
        return web.Response(text=DONE_PAGE.replace("{title}", "Spotify login failed").replace("{msg}", str(exc)),
                            content_type="text/html")


# ---- actions from the phone
async def api_spotify(request):
    action = request.match_info["action"]
    if sp_status() != "ok":
        return web.json_response({"ok": False, "error": "Connect Spotify on the laptop first"}, status=409)
    if action in ("like",) and not sp["uri"]:
        await sp_refresh_player()
    uri = sp["uri"]
    if action == "like":
        if not uri:
            return web.json_response({"ok": False, "error": "Nothing playing on Spotify"})
        method = "DELETE" if sp["liked"] else "PUT"
        st, _ = await sp_api(method, "/me/library", params={"uris": uri})
        if st in (200, 201, 204):
            sp["liked"] = method == "PUT"
            log(f"[spotify] {'liked' if sp['liked'] else 'unliked'} {uri}")
            return web.json_response({"ok": True, "liked": sp["liked"]})
    elif action == "shuffle":
        new = not bool(sp["shuffle"])
        st, _ = await sp_api("PUT", "/me/player/shuffle", params={"state": "true" if new else "false"})
        if st in (200, 202, 204):
            sp["shuffle"] = new
            return web.json_response({"ok": True, "shuffle": new})
    elif action == "repeat":
        order = ["off", "context", "track"]
        new = order[(order.index(sp["repeat"]) + 1) % 3] if sp["repeat"] in order else "context"
        st, _ = await sp_api("PUT", "/me/player/repeat", params={"state": new})
        if st in (200, 202, 204):
            sp["repeat"] = new
            return web.json_response({"ok": True, "repeat": new})
    else:
        return web.json_response({"ok": False, "error": "unknown action"}, status=400)
    sp["dirty"] = True
    log(f"[spotify] {action} failed (HTTP {st})")
    return web.json_response({"ok": False, "error": "Spotify refused that" if st != 404 else "Spotify isn't active - press play first"})


async def api_spotify_playlists(_request):
    if sp_status() != "ok":
        return web.json_response({"ok": False, "error": "Connect Spotify on the laptop first"}, status=409)
    if sp["playlists"] is None or time.time() - sp["playlists_at"] > 120:
        if not sp["me"]:
            st, me = await sp_api("GET", "/me")
            sp["me"] = (me or {}).get("id")
        lists, path, params = [], "/me/playlists", {"limit": 50}
        for _ in range(4):  # up to 200 playlists
            st, page = await sp_api("GET", path, params=params)
            if st != 200 or not page:
                break
            for pl in page.get("items") or []:
                if not pl:
                    continue
                mine = (pl.get("owner") or {}).get("id") == sp["me"] or pl.get("collaborative")
                if mine:  # Spotify only lets you add to your own or collaborative playlists
                    lists.append({"id": pl["id"], "name": pl.get("name") or "Untitled"})
            nxt = page.get("next")
            if not nxt:
                break
            path, params = nxt.replace(API, ""), None
        sp["playlists"], sp["playlists_at"] = lists, time.time()
    return web.json_response({"ok": True, "playlists": sp["playlists"]})


async def api_spotify_playlist_edit(request):
    pid, action = request.match_info["pid"], request.match_info["action"]
    if sp_status() != "ok":
        return web.json_response({"ok": False, "error": "Connect Spotify on the laptop first"}, status=409)
    if not re.fullmatch(r"[A-Za-z0-9]{10,40}", pid):
        return web.json_response({"ok": False, "error": "bad playlist"}, status=400)
    if not sp["uri"]:
        await sp_refresh_player()
    if not sp["uri"]:
        return web.json_response({"ok": False, "error": "Nothing playing on Spotify"})
    if action == "add":
        st, _ = await sp_api("POST", f"/playlists/{pid}/items", body={"uris": [sp["uri"]]})
    elif action == "remove":
        st, _ = await sp_api("DELETE", f"/playlists/{pid}/items", body={"items": [{"uri": sp["uri"]}]})
    else:
        return web.json_response({"ok": False, "error": "unknown action"}, status=400)
    name = next((p["name"] for p in (sp["playlists"] or []) if p["id"] == pid), "playlist")
    if st in (200, 201):
        log(f"[spotify] {action} {sp['uri']} -> {name}")
        return web.json_response({"ok": True, "message": ("Added to " if action == "add" else "Removed from ") + name})
    log(f"[spotify] playlist {action} failed (HTTP {st})")
    return web.json_response({"ok": False, "error": f"Couldn't {action} - Spotify said HTTP {st}"})


# ---------------------------------------------------------------- top processes + End task
# Grouped by app name like Task Manager. Only apps running as YOU can be ended, and a list of
# Windows-critical processes (plus this dashboard and adb) is always protected.
PROTECTED_PROCS = {
    "system", "system idle process", "registry", "memory compression", "secure system", "smss.exe", "csrss.exe",
    "wininit.exe", "winlogon.exe", "services.exe", "lsass.exe", "lsaiso.exe", "svchost.exe", "dwm.exe",
    "explorer.exe", "fontdrvhost.exe", "sihost.exe", "ctfmon.exe", "conhost.exe", "runtimebroker.exe",
    "searchhost.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe", "textinputhost.exe",
    "securityhealthsystray.exe", "securityhealthservice.exe", "msmpeng.exe", "audiodg.exe", "taskhostw.exe",
    "lockapp.exe", "logonui.exe", "userinit.exe", "dllhost.exe", "spoolsv.exe", "wudfhost.exe",
    "python.exe", "pythonw.exe", "adb.exe", "librehardwaremonitor.exe",
}
procs = {"wanted": 0.0, "list": [], "cache": {}, "me": None}


def _my_username():
    if procs["me"] is None:
        try:
            procs["me"] = psutil.Process().username()
        except Exception:
            procs["me"] = ""
    return procs["me"]


def _sample_processes():
    me, cache, groups = _my_username(), procs["cache"], {}
    ncpu = psutil.cpu_count() or 1
    alive = set()
    # read each field directly: psutil shares Process objects between threads, so p.info can be
    # swapped out by another process_iter() call mid-loop (that caused a KeyError 'memory_info')
    for p in psutil.process_iter():
        try:
            pid = p.pid
            alive.add(pid)
            proc = cache.get(pid)
            if proc is None:
                proc = cache[pid] = p
                proc.cpu_percent(None)  # first reading only primes the counter
                cpu = 0.0
            else:
                cpu = proc.cpu_percent(None) / ncpu
            with p.oneshot():
                name = p.name() or "?"
                try:
                    mem = p.memory_info().rss
                except psutil.AccessDenied:
                    mem = 0
                try:
                    user = p.username() or ""
                except psutil.AccessDenied:
                    user = ""  # can't see the owner -> treat as not ours (never offered for End task)
            g = groups.setdefault(name.lower(), {"name": name, "count": 0, "cpu": 0.0, "mem": 0, "own": True})
            g["count"] += 1
            g["cpu"] += cpu
            g["mem"] += mem
            if user != me:
                g["own"] = False
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    for pid in list(cache):
        if pid not in alive:
            cache.pop(pid, None)
    out = []
    for key, g in groups.items():
        if key in ("system idle process",):
            continue
        out.append({"name": g["name"], "count": g["count"], "cpu": round(g["cpu"], 1), "mem_mb": round(g["mem"] / 1048576),
                    "can_end": g["own"] and key not in PROTECTED_PROCS})
    out.sort(key=lambda x: (x["cpu"], x["mem_mb"]), reverse=True)
    return out[:40]


async def processes_loop():
    """Only samples while the phone is looking at the Processes view (saves CPU the rest of the time)."""
    loop = asyncio.get_running_loop()
    while True:
        if time.monotonic() - procs["wanted"] < 10:
            try:
                procs["list"] = await loop.run_in_executor(None, _sample_processes)
            except Exception as exc:
                log(f"[processes] {exc}")
        await asyncio.sleep(2)


async def api_processes(_request):
    procs["wanted"] = time.monotonic()
    return web.json_response({"ok": True, "processes": procs["list"]})


def _end_processes(name):
    key, me, me_pid = name.lower(), _my_username(), os.getpid()
    if key in PROTECTED_PROCS:
        raise PermissionError(f"{name} is protected")
    targets = []
    for p in psutil.process_iter(["name", "username"]):
        try:
            if (p.info["name"] or "").lower() == key and p.info["username"] == me and p.pid != me_pid:
                targets.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if not targets:
        raise LookupError(f"{name} isn't running as you")
    for p in targets:
        try:
            p.terminate()  # polite close first
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _, alive = psutil.wait_procs(targets, timeout=3)
    for p in alive:
        try:
            p.kill()  # still there after 3 s - force it
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return len(targets)


async def api_process_end(request):
    try:
        name = str((await request.json())["name"])[:120]
    except Exception:
        return web.json_response({"ok": False, "error": "send {\"name\": ...}"}, status=400)
    try:
        n = await asyncio.get_running_loop().run_in_executor(None, _end_processes, name)
        log(f"[processes] ended {name} ({n} instance{'s' if n != 1 else ''})")
        procs["wanted"] = time.monotonic()
        return web.json_response({"ok": True, "message": f"Ended {name}" + (f" ({n})" if n > 1 else "")})
    except (PermissionError, LookupError) as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=409)
    except Exception as exc:
        log(f"[processes] ending {name} failed: {exc}")
        return web.json_response({"ok": False, "error": f"Couldn't end {name}"}, status=500)


# ---------------------------------------------------------------- touchpad, keyboard, brightness, signatures
# Mouse/keyboard go through the Windows SendInput API. Note: Windows does not let normal programs
# control windows that run as administrator (e.g. Task Manager in admin mode) - that's a Windows rule.
INPUT_LOG = []  # used only when not on Windows (tests)

if os.name == "nt":
    from ctypes import wintypes
    _ULONG_PTR = ctypes.c_size_t

    # fixed-width types so the layout matches Windows exactly (INPUT is 40 bytes on 64-bit Windows)
    _LONG, _DWORD, _WORD = ctypes.c_int32, ctypes.c_uint32, ctypes.c_uint16

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", _LONG), ("dy", _LONG), ("mouseData", _DWORD),
                    ("dwFlags", _DWORD), ("time", _DWORD), ("dwExtraInfo", _ULONG_PTR)]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", _WORD), ("wScan", _WORD), ("dwFlags", _DWORD),
                    ("time", _DWORD), ("dwExtraInfo", _ULONG_PTR)]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", _DWORD), ("wParamL", _WORD), ("wParamH", _WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", _DWORD), ("u", _INPUTUNION)]

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT
    _user32.MapVirtualKeyW.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    _user32.MapVirtualKeyW.restype = ctypes.c_uint32


def _send(*inputs):
    if os.name != "nt":
        INPUT_LOG.extend(inputs)
        return
    arr = (_INPUT * len(inputs))()
    for i, (kind, a, b, c, flags) in enumerate(inputs):
        if kind == "m":
            arr[i].type = 0
            arr[i].u.mi = _MOUSEINPUT(int(a), int(b), c & 0xFFFFFFFF, flags, 0, 0)
        else:
            arr[i].type = 1
            arr[i].u.ki = _KEYBDINPUT(a, b, flags, 0, 0)
    sent = _user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
    if sent != len(inputs) and time.monotonic() - _input_fail["t"] > 30:
        # 0 = Windows refused it: lock screen, a UAC prompt, or an app running as administrator is in front
        _input_fail["t"] = time.monotonic()
        log(f"[touchpad] Windows refused the input (sent {sent}/{len(inputs)}, error {ctypes.get_last_error()})")


_input_fail = {"t": 0.0}


MOVE, LDOWN, LUP, RDOWN, RUP, WHEEL, HWHEEL = 0x1, 0x2, 0x4, 0x8, 0x10, 0x800, 0x1000
KEYUP, UNICODE = 0x2, 0x4
VK = {"enter": 0x0D, "backspace": 0x08, "tab": 0x09, "esc": 0x1B, "delete": 0x2E, "left": 0x25, "up": 0x26,
      "right": 0x27, "down": 0x28, "home": 0x24, "end": 0x23, "space": 0x20, "win": 0x5B}
COMBOS = {"copy": (0x11, 0x43), "paste": (0x11, 0x56), "cut": (0x11, 0x58), "undo": (0x11, 0x5A),
          "selectall": (0x11, 0x41), "alttab": (0x12, 0x09)}


GAME_KEYS = {"space": 0x20, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "shift": 0x10, "ctrl": 0x11,
             "enter": 0x0D}
_EXTENDED = {0x25, 0x26, 0x27, 0x28}  # arrow keys need the "extended" flag


def _vk(name):
    name = str(name).lower()
    if name in GAME_KEYS:
        return GAME_KEYS[name]
    if len(name) == 1 and name.isalnum():
        return ord(name.upper())
    raise ValueError(f"unknown key '{name}'")


def game_key(vk, down):
    """Press/release a key the way games read it (hardware scan code)."""
    if os.name == "nt":
        scan = _user32.MapVirtualKeyW(vk, 0)
        flags = 0x0008 | (0x0001 if vk in _EXTENDED else 0) | (0 if down else KEYUP)  # SCANCODE | EXTENDED | KEYUP
        _send(("k", 0, scan, 0, flags))
    else:
        _send(("k", vk, 0, 0, 0 if down else KEYUP))


def mouse_move(dx, dy):
    _send(("m", max(-500, min(500, dx)), max(-500, min(500, dy)), 0, MOVE))


def mouse_click(button="left"):
    down, up = (LDOWN, LUP) if button == "left" else (RDOWN, RUP)
    _send(("m", 0, 0, 0, down), ("m", 0, 0, 0, up))


def mouse_button(down=True):
    _send(("m", 0, 0, 0, LDOWN if down else LUP))


def mouse_scroll(dy=0, dx=0):
    if dy:
        _send(("m", 0, 0, int(dy), WHEEL))
    if dx:
        _send(("m", 0, 0, int(dx), HWHEEL))


def key_tap(*vks):
    _send(*[("k", vk, 0, 0, 0) for vk in vks], *[("k", vk, 0, 0, KEYUP) for vk in reversed(vks)])


def zoom(direction):
    """Ctrl + mouse wheel - zooms in browsers, Word, image viewers..."""
    _send(("k", 0x11, 0, 0, 0), ("m", 0, 0, 120 if direction > 0 else -120, WHEEL), ("k", 0x11, 0, 0, KEYUP))


def type_text(text):
    events = []
    for ch in text[:2000]:
        if ch == "\n":
            events += [("k", VK["enter"], 0, 0, 0), ("k", VK["enter"], 0, 0, KEYUP)]
            continue
        units = ch.encode("utf-16-le")
        for j in range(0, len(units), 2):  # emoji etc. need two UTF-16 units
            code = int.from_bytes(units[j:j + 2], "little")
            events += [("k", 0, code, 0, UNICODE), ("k", 0, code, 0, UNICODE | KEYUP)]
    for k in range(0, len(events), 200):
        _send(*events[k:k + 200])


# ---- steering wheel: tilt value from the phone -> left/right keys (partial turns = tapping the key)
# Pick the keys on the phone (Steering wheel -> Keys); saved in shortcuts.json "steering". "" = pedal hidden.
STEER_DEFAULT = {"left": "a", "right": "d", "gas": "up", "brake": "s", "nitro": "space", "respawn": "q", "handbrake": "",
                 "mode": "keys"}
steer = {"v": 0.0, "t": 0.0, "held": None, "pedals": set()}
STEER_WAKE = asyncio.Event()  # set when the phone sends steering, so an idle steering loop reacts at once


_STEER_CACHE = {"mtime": None, "keys": None}


def steer_game():
    """The game running right now (from the play-time tracker), or None."""
    cur = PLAY.get("cur")
    return cur["name"] if cur else None


def steer_keys():
    """Read from shortcuts.json only when it changes (the steering loop asks for this many times a second).
    Each game can have its own setup ("steering_games"); with no game running, or none saved, the default applies."""
    try:
        mtime = SHORTCUTS_FILE.stat().st_mtime
    except OSError:
        mtime = None
    game = steer_game()
    if _STEER_CACHE["keys"] is None or mtime != _STEER_CACHE["mtime"] or game != _STEER_CACHE.get("game"):
        try:
            whole = json.loads(SHORTCUTS_FILE.read_text(encoding="utf-8"))
        except Exception:
            whole = {}
        cfg = whole.get("steering") if isinstance(whole.get("steering"), dict) else {}
        games = whole.get("steering_games") if isinstance(whole.get("steering_games"), dict) else {}
        own = games.get(game) if game and isinstance(games.get(game), dict) else None
        keys = dict(STEER_DEFAULT)
        for src in (cfg, own or {}):
            keys.update({k: v.strip() for k, v in src.items() if k in STEER_DEFAULT and isinstance(v, str)})
        _STEER_CACHE.update({"mtime": mtime, "keys": keys, "game": game, "own": bool(own)})
    return dict(_STEER_CACHE["keys"])


def steer_for():
    """Which setup is in use: the running game's name if it has its own, else "" (the default)."""
    steer_keys()
    return _STEER_CACHE.get("game") or "" if _STEER_CACHE.get("own") else ""  # "" = this pedal isn't used (e.g. Asphalt accelerates by itself, so "gas": "")


STEER_CHOICES = {"gas": {"", "w", "up", "shift"}, "brake": {"s", "down", "ctrl"}, "nitro": {"space", "shift", "ctrl", "n"},
                 "left": {"a", "left"}, "right": {"d", "right"}, "respawn": {"q", ""}, "mode": {"keys", "pad"},
                 "handbrake": {"", "space", "ctrl", "shift", "x"}}


async def api_steer_keys(request):
    """Phone picks which keys the pedals press; saved in shortcuts.json "steering"."""
    try:
        body = await request.json()
        new = {k: str(body[k]).lower().strip() for k in STEER_CHOICES if k in body}
        bad = [k for k, v in new.items() if v not in STEER_CHOICES[k]]
        if bad or not new:
            raise ValueError(bad)
    except Exception:
        return web.json_response({"ok": False, "error": "Not a key option"}, status=400)
    if new.get("mode") == "pad" and not pad_get():
        return web.json_response({"ok": False, "error": PAD["why"] or "Controller mode isn't available"}, status=409)
    try:
        cfg = json.loads(SHORTCUTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return web.json_response({"ok": False, "error": "Couldn't read shortcuts.json"}, status=500)
    release_all_game_keys()  # let go of the old keys before switching
    game = steer_game()
    if game:  # a game is running: this becomes THAT game's setup (starts from what it was using)
        games = cfg.get("steering_games") if isinstance(cfg.get("steering_games"), dict) else {}
        cur = dict(steer_keys())
        cur.update(new)
        games[game] = cur
        cfg["steering_games"] = games
    else:
        cur = cfg.get("steering") if isinstance(cfg.get("steering"), dict) else {}
        cur.update(new)
        cfg["steering"] = cur
    SHORTCUTS_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    log(f"[steer] {'setup for ' + game if game else 'default setup'} now {steer_keys()}")
    return web.json_response({"ok": True, "steer_keys": steer_keys(), "steer_for": steer_for(), "steer_game": game or ""})


def release_all_game_keys():
    keys = steer_keys()
    if PAD["pad"] is not None:
        pad_release()
    for name in ("left", "right", "gas", "brake", "nitro", "respawn", "handbrake"):
        if not keys[name]:
            continue
        try:
            game_key(_vk(keys[name]), False)
        except Exception:
            pass
    steer["held"], steer["v"] = None, 0.0
    steer["pedals"].clear()


# ---- controller mode: a virtual Xbox 360 controller (ViGEmBus driver + the vgamepad package)
# Analog steering on the left stick, GAS = right trigger, BRAKE = left trigger. Nitro / Respawn stay keyboard keys.
PAD = {"pad": None, "why": "", "tried": False, "tried_at": 0.0, "lx": 0.0, "rt": 0.0, "lt": 0.0, "pt": 0.0, "sent": None, "btn": set()}
# Controller-mode buttons, standard Xbox layout (what racing games expect by default - no in-game remapping needed):
PAD_BUTTONS = {"nitro": "XUSB_GAMEPAD_A", "handbrake": "XUSB_GAMEPAD_X"}


@functools.lru_cache(maxsize=1)
def pad_installed():  # checked once per run - restart the dashboard after installing
    import importlib.util
    return importlib.util.find_spec("vgamepad") is not None


_DRIVER = {"t": 0.0, "on": False}


def pad_driver_installed():
    """Is the ViGEmBus driver (the virtual controller "socket") on this laptop? Re-checked every 10 s."""
    if os.name != "nt":
        return False
    if time.monotonic() - _DRIVER["t"] > 10:
        _DRIVER["t"] = time.monotonic()
        try:
            import winreg
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\ViGEmBus"))
            _DRIVER["on"] = True
        except OSError:
            _DRIVER["on"] = False
    return _DRIVER["on"]


# The ViGEmBus driver the README recommends (last release, signed, works on Windows 10/11), pinned by fingerprint.
VIGEM_URL = "https://github.com/nefarius/ViGEmBus/releases/download/v1.22.0/ViGEmBus_1.22.0_x64_x86_arm64.exe"
VIGEM_SHA256 = "89220a7865076b342892f98865f3499fb7c4cfd673159e89d352c360fd014c6a"


def pad_get():
    # try again 10 s after a failure, so installing the driver works without restarting the dashboard
    if PAD["pad"] is None and (not PAD["tried"] or time.monotonic() - PAD["tried_at"] > 10):
        first = not PAD["tried"]
        PAD["tried"], PAD["tried_at"] = True, time.monotonic()
        try:
            import vgamepad
            PAD["pad"] = vgamepad.VX360Gamepad()
            PAD["why"] = ""
            log("[pad] virtual Xbox controller ready")
        except ImportError:
            PAD["why"] = "Controller mode isn't available here (the vgamepad package isn't installed)"
        except Exception as exc:
            PAD["why"] = ("Controller driver (ViGEmBus) isn't installed on the laptop" if not pad_driver_installed()
                          else "Controller driver isn't working - reinstall ViGEmBus")
            if first:
                log(f"[pad] {exc.__class__.__name__}: {exc}")
        if PAD["why"] and first:
            log(f"[pad] {PAD['why']}")
    return PAD["pad"]


async def api_pad_driver(request):
    """POST /api/pad/driver: download the official ViGEmBus 1.22.0 installer (checked against its fingerprint)
    and start it on the laptop - Windows then asks the person there to approve it."""
    if _local_port(request) == REMOTE_PORT:
        return web.json_response({"ok": False, "error": "Can't install drivers through Remote mode"}, status=403)
    if os.name != "nt":
        return web.json_response({"ok": False, "error": "Windows only"}, status=400)
    if pad_driver_installed():
        return web.json_response({"ok": True, "already": True})
    setup = HERE / "_update" / VIGEM_URL.rsplit("/", 1)[1]
    try:
        if not (setup.is_file() and hashlib.sha256(setup.read_bytes()).hexdigest() == VIGEM_SHA256):
            async with HTTP["session"].get(VIGEM_URL, timeout=ClientTimeout(total=300)) as r:
                if r.status != 200:
                    raise RuntimeError(f"download failed ({r.status})")
                data = await read_capped(r, 20 * 1024 * 1024)
            if hashlib.sha256(data).hexdigest() != VIGEM_SHA256:
                raise RuntimeError("the driver download doesn't match its fingerprint - refused")
            setup.parent.mkdir(exist_ok=True)
            setup.write_bytes(data)
        os.startfile(str(setup))   # same as double-clicking it: Windows shows its approval prompt
    except Exception as exc:
        log(f"[pad] driver install failed: {exc}")
        return web.json_response({"ok": False, "error": f"Couldn't start the driver install: {exc}"}, status=500)
    PAD["tried_at"] = 0.0   # check again soon
    log("[pad] started the ViGEmBus driver installer")
    return web.json_response({"ok": True})


def pad_mode():
    return steer_keys()["mode"] == "pad" and pad_get() is not None


def pad_push(force=False):
    pad = PAD["pad"]
    if pad is None:
        return
    vals = (round(PAD["lx"], 3), round(PAD["rt"], 3), round(PAD["lt"], 3))
    if not force and vals == PAD["sent"]:
        return
    try:
        pad.left_joystick_float(x_value_float=vals[0], y_value_float=0.0)
        pad.right_trigger_float(value_float=vals[1])
        pad.left_trigger_float(value_float=vals[2])
        pad.update()
        PAD["sent"] = vals
    except Exception as exc:
        log(f"[pad] update failed: {exc}")


def pad_button(name, down):
    pad = PAD["pad"]
    if pad is None or name not in PAD_BUTTONS:
        return
    try:
        import vgamepad
        btn = getattr(vgamepad.XUSB_BUTTON, PAD_BUTTONS[name])
        (pad.press_button if down else pad.release_button)(button=btn)
        pad.update()
        (PAD["btn"].add if down else PAD["btn"].discard)(name)
    except Exception as exc:
        log(f"[pad] button {name} failed: {exc}")


def pad_release():
    for name in list(PAD["btn"]):
        pad_button(name, False)
    PAD.update(lx=0.0, rt=0.0, lt=0.0)
    pad_push(force=True)


async def steering_loop():
    """Turns the steering value into key presses. |v| < 0.08: nothing. |v| > 0.85: key held.
    In between: the key is pressed for that fraction of every 60 ms - a gentle turn."""
    period = 0.06
    while True:
        idle = (time.monotonic() - steer["t"] > 1 and not steer["held"]
                and (PAD["pad"] is None or not (PAD.get("lx") or PAD.get("rt") or PAD.get("lt"))))
        if idle:  # nobody is steering: sleep until the phone sends something (was waking 100x a second)
            try:
                await asyncio.wait_for(STEER_WAKE.wait(), 0.5)
            except asyncio.TimeoutError:
                pass
            STEER_WAKE.clear()
            if time.monotonic() - steer["t"] > 1:
                continue
        else:
            await asyncio.sleep(0.01)
        # Phone went quiet (it stalls now and then): hold the last turn only 0.15 s, then ease back to straight
        # by 0.4 s - instead of keeping the car turning for half a second.
        age = time.monotonic() - steer["t"]
        v = steer["v"] * max(0.0, min(1.0, (0.4 - age) / 0.25)) if age > 0.15 else steer["v"]
        if PAD["pad"] is not None and steer_keys()["mode"] == "pad":
            if steer["held"]:  # coming from keyboard mode: let go of the steering key
                try:
                    game_key(_vk(steer_keys()[steer["held"]]), False)
                except Exception:
                    pass
                steer["held"] = None
            PAD["lx"] = v
            if time.monotonic() - PAD["pt"] > 1.5:  # phone resends held pedals every 0.4 s; silence = let go
                PAD["rt"] = PAD["lt"] = 0.0
            pad_push()
            continue
        mag = abs(v)
        side = "right" if v > 0 else "left"
        if mag < 0.08:
            want = None
        elif mag > 0.85:
            want = side
        else:
            want = side if (time.monotonic() % period) / period < mag else None
        if want != steer["held"]:
            keys = steer_keys()
            try:
                if steer["held"]:
                    game_key(_vk(keys[steer["held"]]), False)
                if want:
                    game_key(_vk(keys[want]), True)
            except Exception as exc:
                log(f"[steering] {exc}")
            steer["held"] = want


_last_click = {"t": 0.0}


_blocked_note = {"t": 0.0}


STEER_STATS = {"max": 0.0, "slow": 0, "phone": 0.0}  # steering message gaps this minute (lag check)
LINK_NOW = {}  # which link the phone's live connection uses right now ("cable/ADB" or "Wi-Fi link")
INPUT_COUNT = collections.Counter()  # what the phone sent this minute (logged once a minute, only if anything came)
INPUT_NAMES = {"move": "moves", "click": "clicks", "down": "presses", "scroll": "scrolls", "zoom": "zooms",
               "text": "typing", "key": "keys", "steer": "steering", "pedal": "pedals"}


async def input_log_loop():
    """So 'the laptop zoomed by itself' can be checked: did the phone send it or not?"""
    while True:
        await asyncio.sleep(60)
        if INPUT_COUNT:
            parts = [f"{n} {INPUT_NAMES.get(k, k)}" for k, n in INPUT_COUNT.most_common() if k != "steer"]
            if INPUT_COUNT.get("steer"):
                parts.append(f"steering ({INPUT_COUNT['steer']} updates, longest wait {round(STEER_STATS['max'] * 1000)} ms, "
                             f"{STEER_STATS['slow']} waits over 250 ms, phone's own longest pause "
                             f"{round(STEER_STATS['phone'] * 1000)} ms, via {LINK_NOW.get('kind', '?')})")
            STEER_STATS.update(max=0.0, slow=0, phone=0.0)
            log(f"[input] last minute from the phone: {', '.join(parts)}")
            INPUT_COUNT.clear()


def handle_input(msg):
    t = msg.get("t")
    if t == "k":
        return  # keep-awake tick from the phone (stops Android's Wi-Fi power saving adding lag) - nothing to do
    INPUT_COUNT[str(t)[:10]] += 1
    if screen_is_off():
        # never wake the laptop from the phone by accident; let go of anything held, ignore the rest
        if t == "steer":
            steer["v"] = 0.0
            return
        elif t == "pedal" and not msg.get("down"):
            pass  # releasing is always allowed
        else:
            if time.monotonic() - _blocked_note["t"] > 60:
                _blocked_note["t"] = time.monotonic()
                log("[screen] ignoring touchpad/keyboard input - laptop screen is off or lid is closed")
            return
    if t == "click":
        now = time.monotonic()
        if now - _last_click["t"] < 0.10:  # two clicks within 100 ms can't be a human - it's a duplicate
            return
        _last_click["t"] = now
    if t == "move":
        mouse_move(float(msg.get("dx", 0)), float(msg.get("dy", 0)))
    elif t == "click":
        mouse_click("right" if msg.get("b") == "right" else "left")
    elif t == "down":
        mouse_button(True)
    elif t == "up":
        mouse_button(False)
    elif t == "scroll":
        mouse_scroll(int(msg.get("dy", 0)), int(msg.get("dx", 0)))
    elif t == "zoom":
        zoom(int(msg.get("d", 1)))
    elif t == "steer":
        now = time.monotonic()
        gap = now - steer["t"]
        if gap < 5:  # same drive: how long did we wait for this message? (a long wait = the car kept its last turn)
            STEER_STATS["max"] = max(STEER_STATS["max"], gap)
            STEER_STATS["slow"] += gap > 0.25
        try:  # the phone's own gap since its last send: big here too = the PHONE froze, not the link
            STEER_STATS["phone"] = max(STEER_STATS["phone"], float(msg.get("g") or 0) / 1000)
        except (TypeError, ValueError):
            pass
        steer["v"] = max(-1.0, min(1.0, float(msg.get("v", 0))))
        steer["t"] = now
        STEER_WAKE.set()
    elif t == "pedal":
        name = str(msg.get("k"))
        if name in ("gas", "brake") and pad_mode():
            val = msg.get("v")
            val = (1.0 if msg.get("down") else 0.0) if val is None else max(0.0, min(1.0, float(val)))
            PAD["rt" if name == "gas" else "lt"] = val
            PAD["pt"] = time.monotonic()
            pad_push()
        elif name in PAD_BUTTONS and pad_mode():
            pad_button(name, bool(msg.get("down")))
        elif name in ("gas", "brake", "nitro", "respawn", "handbrake") and steer_keys()[name]:
            down = bool(msg.get("down"))
            game_key(_vk(steer_keys()[name]), down)
            (steer["pedals"].add if down else steer["pedals"].discard)(name)
    elif t == "text":
        type_text(str(msg.get("s", "")))
    elif t == "key":
        name = str(msg.get("k", ""))
        if name in VK:
            key_tap(VK[name])
        elif name in COMBOS:
            key_tap(*COMBOS[name])


async def api_ws(request):
    """Live connection for the touchpad and keyboard (much faster than one request per movement)."""
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    port = _local_port(request)
    via = "Wi-Fi link" if port == LAN_TOUCHPAD_PORT else "Remote mode" if port == REMOTE_PORT else "cable/ADB"
    push = asyncio.create_task(_push_state(ws, port == REMOTE_PORT)) if request.query.get("push") == "1" else None
    log(f"[touchpad] phone connected ({via}{', live updates' if push else ''})")
    count = 0
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
                for m in (data if isinstance(data, list) else [data]):
                    t = m.get("t")
                    if t == "v":  # what the phone is showing
                        VIEW.update({"at": time.monotonic(), "page": str(m.get("p") or "")[:12], "tool": str(m.get("tool") or "")[:12]})
                        if VIEW["tool"] == "procs":
                            procs["wanted"] = time.monotonic()
                        continue
                    if t != "k":  # keep-awake ticks aren't real input
                        count += 1
                    if t == "steer":
                        LINK_NOW["kind"] = via
                    handle_input(m)
            except Exception as exc:
                log(f"[touchpad] {type(exc).__name__}: {exc}")
    finally:
        if push:
            push.cancel()
        log(f"[touchpad] phone disconnected ({via}, {count} inputs)")
        try:
            mouse_button(False)  # never leave the left button stuck down if the phone disconnects mid-drag
            release_all_game_keys()  # ...or a steering/gas key held down
        except Exception:
            pass
    return ws


# ---- brightness (laptop screen, through Windows' WMI)
def _ps_brightness_get():
    out = _run_ps("(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop "
                  "| Select-Object -First 1).CurrentBrightness")
    return int(out) if out.strip().isdigit() else None


def _ps_brightness_set(level):
    level = max(0, min(100, int(level)))
    _run_ps("Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop "
            f"| Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{{Timeout=1; Brightness={level}}} | Out-Null")


async def brightness_loop():
    if os.name != "nt":
        state["brightness"] = None
        return
    loop = asyncio.get_running_loop()
    first = True
    while True:
        try:
            level = await loop.run_in_executor(None, _ps_brightness_get)
        except Exception:
            level = None
        state["brightness"] = level
        if first:
            state["status"]["brightness"] = "ok" if level is not None else "not supported on this screen"
            first = False
            if level is None:
                return  # e.g. desktop monitor without WMI brightness - stop asking
        # reading brightness starts PowerShell, so only check often while the Controls page is on screen
        for _ in range(120):
            await asyncio.sleep(1)
            if _ >= 14 and VIEW["page"] == "ctl" and viewer_active(15):
                break


async def api_brightness(request):
    try:
        level = int(float((await request.json())["level"]))
    except Exception:
        return web.json_response({"ok": False, "error": "send {\"level\": 0-100}"}, status=400)
    if state.get("brightness") is None:
        return web.json_response({"ok": False, "error": "Brightness isn't supported on this screen"}, status=503)
    try:
        await asyncio.get_running_loop().run_in_executor(None, _ps_brightness_set, level)
        state["brightness"] = max(0, min(100, level))
        return web.json_response({"ok": True})
    except Exception as exc:
        log(f"[brightness] failed: {exc}")
        return web.json_response({"ok": False, "error": "Couldn't change brightness"}, status=500)




# ---------------------------------------------------------------- web server
def load_key():
    if TOKEN_FILE.exists():
        key = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if key:
            return key
    key = secrets.token_urlsafe(16)  # 128-bit; older installs keep their existing key
    TOKEN_FILE.write_text(key, encoding="utf-8")
    return key


KEY = load_key()


def _local_port(request):
    try:
        return request.transport.get_extra_info("sockname")[1]
    except Exception:
        return None


_CORS = {"Access-Control-Allow-Origin": PAGE_ORIGIN, "Access-Control-Allow-Headers": "X-Key, X-Display, X-Have, Content-Type",
         "Access-Control-Allow-Methods": "GET, POST", "Access-Control-Max-Age": "600", "Vary": "Origin"}


ALLOWED_ORIGINS = {f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"}


def _is_tailnet(ip):
    """Tailscale gives every device an address in 100.64.0.0/10 (or fd7a:115c:a1e0::/48)."""
    import ipaddress
    try:
        addr = ipaddress.ip_address((ip or "").split("%")[0])
    except ValueError:
        return False
    return addr in ipaddress.ip_network("100.64.0.0/10") or addr in ipaddress.ip_network("fd7a:115c:a1e0::/48")


def tailscale_ip():
    """This laptop's Tailscale address, or None if Tailscale isn't installed/connected."""
    for name, addrs in psutil.net_if_addrs().items():
        for a in addrs:
            if a.family == socket.AF_INET and _is_tailnet(a.address):
                return a.address
    return None


REMOTE_PATHS = ("/", "/manifest.json", "/sw.js", "/icon-192.png", "/icon-512.png")


@web.middleware
async def remote_guard(request, handler):
    """Remote mode (port 8767): only devices on your own Tailscale network, only the dashboard + /api,
    and the key is needed even to see the page. Setup pages (Spotify, GitHub) stay laptop-only."""
    if _local_port(request) != REMOTE_PORT:
        return await handler(request)
    if not _is_tailnet(request.remote):
        log(f"[remote] refused {request.remote} (not one of your Tailscale devices)")
        raise web.HTTPForbidden()
    if not allowed("remote"):
        return web.Response(status=403, text="Remote mode is switched off in Settings > Laptop access on the dashboard.")
    if not (request.path.startswith("/api/") or request.path in REMOTE_PATHS):
        raise web.HTTPNotFound()
    if request.path == "/" and not secrets.compare_digest(request.query.get("key", ""), KEY):
        return web.Response(status=401, text="Open the link with your dashboard key (see README: Remote mode).")
    return await handler(request)


@web.middleware
async def host_origin_guard(request, handler):
    """Blocks two browser tricks: DNS rebinding (a website pretending to be this computer - caught by
    the Host header) and cross-site requests (another website pressing our buttons - caught by Origin)."""
    host = (request.headers.get("Host") or "").lower()
    port = _local_port(request)
    if port == LAN_TOUCHPAD_PORT:
        ok_host = re.fullmatch(r"\d+\.\d+\.\d+\.\d+:%d" % LAN_TOUCHPAD_PORT, host) is not None
    elif port == REMOTE_PORT:  # the Tailscale IP or its MagicDNS name (laptop.tailnet-name.ts.net)
        ok_host = re.fullmatch(r"(100\.\d+\.\d+\.\d+|[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net):%d" % REMOTE_PORT, host) is not None
        origin = request.headers.get("Origin")
        if ok_host and origin and origin != f"http://{host}" and (request.method not in ("GET", "HEAD", "OPTIONS") or request.path == "/api/ws"):
            log(f"[security] blocked remote {request.method} {request.path} from {origin[:60]}")
            raise web.HTTPForbidden()
        if ok_host:
            return await handler(request)
    else:
        ok_host = host in (f"localhost:{PORT}", f"127.0.0.1:{PORT}", "localhost", "127.0.0.1")
    if not ok_host:
        log(f"[security] blocked request with unexpected Host '{host[:60]}'")
        raise web.HTTPMisdirectedRequest()
    origin = request.headers.get("Origin")
    changes_something = request.method not in ("GET", "HEAD", "OPTIONS") or request.path == "/api/ws"
    if origin and changes_something and origin not in ALLOWED_ORIGINS:
        log(f"[security] blocked {request.method} {request.path} from another website ({origin[:60]})")
        raise web.HTTPForbidden()
    return await handler(request)


@web.middleware
async def lan_guard(request, handler):
    """Anything arriving on the Wi-Fi port must be dashboard data (/api/...) requested by the phone itself."""
    if _local_port(request) != LAN_TOUCHPAD_PORT:
        return await handler(request)
    phone = _load_phone_ip()
    # the phone, or the laptop itself (the dashboard opened on the laptop also tries the Wi-Fi route)
    if not phone or (request.remote != phone and request.remote != laptop_ip_for(phone)):
        log(f"[wifi-link] refused connection from {request.remote} (only the phone {phone} is allowed)")
        raise web.HTTPForbidden()
    if not request.path.startswith("/api/"):
        raise web.HTTPNotFound()
    if request.method == "OPTIONS":  # browser pre-check before a cross-address request
        return web.Response(status=204, headers=_CORS)
    try:
        resp = await handler(request)
    except web.HTTPException as exc:
        exc.headers.update(_CORS)
        raise
    if not resp.prepared:  # websockets are already started; normal replies get the CORS headers
        resp.headers.update(_CORS)
    return resp


@web.middleware
async def auth(request, handler):
    if request.path.startswith("/api/"):
        given = request.headers.get("X-Key") or request.query.get("key", "")
        if not secrets.compare_digest(given, KEY):
            return web.json_response({"error": "bad key"}, status=401)
    return await handler(request)


async def page(_request):
    return web.FileResponse(HERE / "dashboard.html", headers={"Cache-Control": "no-store"})


MANIFEST = {
    "name": "The DeskBoard",
    "short_name": "DeskBoard",
    "start_url": "/?source=app",
    "scope": "/",
    "display": "fullscreen",
    "orientation": "landscape",
    "background_color": "#07080c",
    "theme_color": "#07080c",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
}
APP_FLAG = HERE / "app_installed.flag"


async def manifest(_request):
    return web.json_response(MANIFEST, content_type="application/manifest+json")


def static_file(name, ctype):
    async def handler(_request):
        return web.FileResponse(HERE / name, headers={"Content-Type": ctype, "Cache-Control": "no-cache"})
    return handler


VIEW = {"at": 0.0, "page": None, "tool": None}  # what the phone is showing (sent over the live connection)


def viewer_active(seconds=30):
    """Is a phone looking at the dashboard right now? (background checks slow down when nobody is)"""
    return time.monotonic() - VIEW["at"] < seconds


def build_state(remote):
    try:
        ui_version = int((HERE / "dashboard.html").stat().st_mtime)
    except Exception:
        ui_version = 0
    lan = None if remote else laptop_ip_for(_load_phone_ip())
    lan_base = f"http://{lan}:{LAN_TOUCHPAD_PORT}" if lan else None
    return {**state, "server_time": time.time(), "ui_version": ui_version, "lan_base": lan_base, "remote": remote,
            "remote_url": f"http://{REMOTE['ip']}:{REMOTE_PORT}" if REMOTE.get("ip") else None,
            "steer_keys": steer_keys(), "steer_for": steer_for(), "steer_game": steer_game() or "", "display": display_status(), "settings": SETTINGS,
            "pad": {"ok": PAD["pad"] is not None, "installed": pad_installed(), "why": PAD["why"],
                    "driver": pad_driver_installed(), "can_install_driver": os.name == "nt" and pad_installed()},
            "update": update_public()}


def _part_hash(value):
    return hashlib.md5(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:12]


async def api_state(request):
    # once the phone opens the installed app, stop popping the page open in Chrome on reconnect
    if request.headers.get("X-Display") == "app" and not APP_FLAG.exists():
        try:
            APP_FLAG.write_text("1", encoding="utf-8")
            log("[app] dashboard is running as an installed app - auto-open in Chrome turned off")
        except Exception:
            pass
    VIEW["at"] = time.monotonic()
    out = build_state(_local_port(request) == REMOTE_PORT)
    # Bandwidth saver: slow-changing parts are only sent when they changed since the phone's last copy.
    have = dict(part.split("=", 1) for part in (request.headers.get("X-Have") or "").split(";") if "=" in part)
    hashes = {}
    for k in SLOW_KEYS:
        if k in out:
            h = _part_hash(out[k])
            hashes[k] = h
            if have.get(k) == h:
                del out[k]
    out["_h"] = hashes
    return web.json_response(out)


async def _push_state(ws, remote):
    """Live updates: send only the parts that changed, as soon as they change (checked 4x a second).
    The phone stops asking every second while these arrive, so there's less Wi-Fi chatter and no waiting."""
    sent, last_send = {}, 0.0
    while not ws.closed:
        try:
            out = build_state(remote)
            changed = {}
            for k, v in out.items():
                if k == "server_time":
                    continue
                h = _part_hash(v)
                if sent.get(k) != h:
                    sent[k] = h
                    changed[k] = v
            now = time.monotonic()
            if changed or now - last_send > 5:  # nothing new for 5 s -> a tiny "still here"
                changed["server_time"] = out["server_time"]
                await ws.send_str(json.dumps({"t": "s", "s": changed}, default=str))
                last_send = now
        except (ConnectionResetError, RuntimeError):
            return
        except Exception as exc:
            log(f"[push] {type(exc).__name__}: {exc}")
            return
        await asyncio.sleep(0.25)


SLOW_KEYS = ("games", "shortcuts", "notifications", "spotify", "weather", "steer_keys", "pad", "status", "github",
             "settings", "calendar", "todo", "fx", "sites", "releases", "holidays")


async def api_art(_request):
    if not art["bytes"]:
        raise web.HTTPNotFound()
    return web.Response(body=art["bytes"], content_type=art["mime"],
                        headers={"Cache-Control": "private, max-age=86400"})


async def api_media(request):
    action = request.match_info["action"]
    if not HAVE_MEDIA:
        return web.json_response({"ok": False, "error": "media not available"}, status=503)
    try:
        manager = await MediaManager.request_async()
        session = manager.get_current_session()
        if session is None:
            log(f"[button] {action} -> nothing playing on the laptop")
            return web.json_response({"ok": False, "error": "nothing playing"})
        app_name = _app_name(session.source_app_user_model_id)
        if action == "toggle":
            ok = await session.try_toggle_play_pause_async()
        elif action == "next":
            ok = await session.try_skip_next_async()
        elif action == "prev":
            ok = await session.try_skip_previous_async()
        else:
            return web.json_response({"ok": False, "error": "unknown action"}, status=400)
        log(f"[button] {action} -> {app_name}: {'done' if ok else 'app refused'}")
        return web.json_response({"ok": bool(ok)})
    except Exception as exc:
        log(f"[button] {action} failed: {exc}")
        return web.json_response({"ok": False, "error": str(exc)}, status=500)


# ---------------------------------------------------------------- USB link (adb reverse)
def find_adb():
    """adb.exe locations, in order: DD_ADB, this folder's platform-tools, Desktop\\platform-tools, PATH."""
    candidates = [
        os.environ.get("DD_ADB", ""),
        str(HERE / "platform-tools" / "adb.exe"),
        str(Path.home() / "Desktop" / "platform-tools" / "adb.exe"),
        str(Path.home() / "OneDrive" / "Desktop" / "platform-tools" / "adb.exe"),
        shutil.which("adb") or "",
    ]
    return next((c for c in candidates if c and Path(c).is_file()), None)


async def read_capped(resp, limit):
    """The WHOLE response body, refusing anything bigger than `limit` bytes.
    (resp.content.read(n) is NOT enough - it returns whatever has arrived so far, often just one chunk.)"""
    size = resp.headers.get("Content-Length")
    if size and size.isdigit() and int(size) > limit:
        raise RuntimeError("download is too big - refused")
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(256 * 1024):
        buf += chunk
        if len(buf) > limit:
            raise RuntimeError("download is too big - refused")
    return bytes(buf)


ADB_ZIP_URL = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"


async def download_adb():
    """First run without adb: fetch Google's platform-tools (about 7 MB) into this folder. Windows only."""
    if os.name != "nt":
        return None
    log("[USB] adb not found - downloading Google's platform-tools (one time)...")
    try:
        async with HTTP["session"].get(ADB_ZIP_URL, timeout=ClientTimeout(total=300)) as r:
            if r.status != 200:
                raise RuntimeError(f"download failed ({r.status})")
            data = await read_capped(r, 80 * 1024 * 1024)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist():
                parts = info.filename.replace("\\", "/").split("/")
                if parts[0] != "platform-tools" or ".." in parts or info.filename.startswith("/") or info.is_dir():
                    continue   # only files inside platform-tools/
                dest = HERE.joinpath(*parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(z.read(info))
        adb = find_adb()
        log(f"[USB] platform-tools downloaded: {adb}" if adb else "[USB] platform-tools download had no adb.exe")
        return adb
    except Exception as exc:
        log(f"[USB] couldn't download platform-tools: {exc}")
        return None


ADB_NOW = {"adb": None, "serial": None, "seen": None}


def _is_usb_serial(serial):
    """USB serials are the phone's own serial number. Wi-Fi ones are ip:port, or (newer wireless debugging)
    names like adb-ABC123XYZ-AbCd._adb-tls-connect._tcp - those have no colon but are NOT the cable."""
    return ":" not in serial and "._adb-tls" not in serial and not serial.endswith("._tcp")


def _adb_seen(devs):
    """One readable line for the log: what adb can see right now (helps when the cable 'does nothing')."""
    if not devs:
        return "nothing (no USB device, no wireless connection)"
    meaning = {"device": "OK", "unauthorized": "waiting for 'Allow USB debugging' on the phone",
               "offline": "offline (unplug and replug, or restart the phone)"}
    return ", ".join(f"{'USB' if _is_usb_serial(sr) else 'Wi-Fi'} {sr[:6]}... {meaning.get(st, st)}" for sr, st in devs.items())  # how usb_loop currently reaches the phone (for the Wi-Fi check)

# ---- phone Wi-Fi check: signal strength (from the phone) + ping laptop -> phone (20 x)
WIFI_CHECK = {"running": False}


def _wifi_verdict(rssi, freq, loss, avg, jitter):
    tips = []
    if rssi is not None:
        if rssi <= -75:
            tips.append("Weak signal - move the phone closer to the router or clear the line of sight.")
        elif rssi <= -67:
            tips.append("Signal is only fair - a little closer to the router would help.")
    if loss and loss >= 5:
        tips.append("Packets are being lost - usually interference or a busy 2.4 GHz channel.")
    if jitter is not None and jitter > 30:
        tips.append("Delay jumps around a lot - other devices or a crowded channel on 2.4 GHz.")
    if avg is not None and avg > 60 and not tips:
        tips.append("Slow replies - the router may be busy; try a different 2.4 GHz channel (1, 6 or 11).")
    good = not tips
    return ("Good" if good else "Weak" if (rssi is not None and rssi <= -75) or (loss or 0) >= 10 else "OK"), \
        tips or ["Looks healthy. If it still lags, plug the cable in for the touchpad."]


async def _run_wifi_check():
    WIFI_CHECK.clear()
    WIFI_CHECK.update(running=True, at=None)
    res = {"rssi": None, "speed": None, "freq": None, "ssid": None, "avg": None, "jitter": None, "loss": None, "max": None}
    try:
        adb, serial = ADB_NOW.get("adb"), ADB_NOW.get("serial")
        if adb and serial:
            _, out = await _adb(adb, "-s", serial, "shell", "dumpsys wifi | grep -m1 'mWifiInfo'", timeout=10)
            for key, rx in (("rssi", r"RSSI: (-?\d+)"), ("speed", r"Link speed: (\d+)"), ("freq", r"Frequency: (\d+)")):
                m = re.search(rx, out)
                if m:
                    res[key] = int(m.group(1))
            m = re.search(r'SSID: "?([^",]+)"?,', out)
            if m:
                res["ssid"] = m.group(1)
        ip = _load_phone_ip()
        if ip and os.name == "nt":
            extra = {"creationflags": 0x08000000}
            proc = await asyncio.create_subprocess_exec("ping", "-n", "20", "-w", "1000", ip,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **extra)
            out, _ = await asyncio.wait_for(proc.communicate(), 40)
            text = out.decode(errors="replace")
            times = [int(t) for t in re.findall(r"time[=<](\d+)ms", text)]
            res["loss"] = round(100 * (20 - len(times)) / 20)
            if times:
                res["avg"] = round(sum(times) / len(times))
                res["max"] = max(times)
                res["jitter"] = round(sum(abs(a - b) for a, b in zip(times, times[1:])) / max(1, len(times) - 1))
        verdict, tips = _wifi_verdict(res["rssi"], res["freq"], res["loss"], res["avg"], res["jitter"])
        WIFI_CHECK.update(res, verdict=verdict, tips=tips, at=time.time(),
                          note=None if ADB_NOW.get("serial") else "Signal strength needs the phone connected through adb.")
        log(f"[wifi-check] {verdict}: signal {res['rssi']} dBm, link {res['speed']} Mbps, {res['freq']} MHz, "
            f"ping to phone avg {res['avg']} ms / max {res['max']} / jitter {res['jitter']} / loss {res['loss']}%")
    except Exception as exc:
        WIFI_CHECK.update(error="Check failed - try again", at=time.time())
        log(f"[wifi-check] failed: {exc.__class__.__name__}: {exc}")
    finally:
        WIFI_CHECK["running"] = False


async def api_wifi_check(request):
    if request.method == "POST":
        if WIFI_CHECK.get("running"):
            return web.json_response({"ok": False, "error": "Already running"}, status=409)
        asyncio.create_task(_run_wifi_check())
        return web.json_response({"ok": True})
    return web.json_response(WIFI_CHECK)


PHONE_FILE = HERE / "phone.json"   # remembers the phone's Wi-Fi address for wireless mode
ADB_TCP_PORT = 5555


_PHONE_IP = {"mtime": None, "ip": None}


def _load_phone_ip():
    """Re-read phone.json only when it changes (this is checked on every Wi-Fi request)."""
    try:
        mtime = PHONE_FILE.stat().st_mtime
    except OSError:
        return None
    if mtime != _PHONE_IP["mtime"]:
        try:
            ip = json.loads(PHONE_FILE.read_text(encoding="utf-8")).get("ip")
            ip = ip if ip and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip) else None
        except Exception:
            ip = None
        _PHONE_IP.update({"mtime": mtime, "ip": ip})
    return _PHONE_IP["ip"]


def _load_phone_serial():
    try:
        return json.loads(PHONE_FILE.read_text(encoding="utf-8")).get("serial") or None
    except Exception:
        return None


def _update_phone_file(**changes):
    """Merge changes into phone.json (ip, serial, boot) without losing the other keys."""
    try:
        data = json.loads(PHONE_FILE.read_text(encoding="utf-8"))
        data = data if isinstance(data, dict) else {}
    except Exception:
        data = {}
    data.update({k: v for k, v in changes.items() if v is not None})
    try:
        PHONE_FILE.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def _save_phone_ip(ip, serial=None):
    _update_phone_file(ip=ip, serial=serial)


async def check_phone_restart(adb, serial):
    """Ask the phone when it last started. If that changed since last time, log when and why
    (Android's boot reason, e.g. 'reboot', 'shutdown,battery' = battery ran out, 'reboot,ota' = update)."""
    code, out = await _adb(adb, "-s", serial, "shell", "cat /proc/uptime; getprop sys.boot.reason", timeout=8)
    lines = out.splitlines()
    m = re.match(r"(\d+(?:\.\d+)?)\s", lines[0] + " ") if code == 0 and lines else None
    if not m:
        return
    boot = int(time.time() - float(m.group(1)))
    reason = lines[1].strip() if len(lines) > 1 and lines[1].strip() else "unknown"
    try:
        last = json.loads(PHONE_FILE.read_text(encoding="utf-8")).get("boot")
    except Exception:
        last = None
    if last is None or abs(boot - int(last)) > 120:  # uptime readings wobble a little - only a real restart counts
        when = datetime.fromtimestamp(boot).strftime("%Y-%m-%d %H:%M")
        if last is None:
            log(f"[phone] phone has been on since {when} (last start reason: {reason})")
        else:
            log(f"[phone] the phone RESTARTED at {when} - reason: {reason}")
        _update_phone_file(boot=boot)


SEARCH_EVERY = 60  # seconds between network searches while the phone can't be found


def _search_prefixes(old_ip):
    """Which home networks (x.y.z.) to search: the one the phone was last on, plus the laptop's own."""
    prefixes = []
    for ip in [old_ip] + [a.address for addrs in psutil.net_if_addrs().values() for a in addrs
                         if a.family == socket.AF_INET]:
        if not ip:
            continue
        p = ip.rsplit(".", 1)[0] + "."
        private = ip.startswith(("192.168.", "10.")) or re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip)
        if private and p not in prefixes:
            prefixes.append(p)
    return prefixes[:3]  # never more than a few networks (VPNs, virtual adapters...)


async def _port_open(ip, port, timeout=0.6):
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
        writer.close()
        return True
    except Exception:
        return False


async def find_phone_on_network(adb, old_ip, serial):
    """The phone's Wi-Fi address changed (the router gave it a new one). Look for it on the home network:
    any address with wireless ADB open (port 5555) is tried, and only accepted if adb says it is
    authorised for this laptop AND (when known) its serial number matches. Returns the new IP or None."""
    own = {a.address for addrs in psutil.net_if_addrs().values() for a in addrs if a.family == socket.AF_INET}
    sem = asyncio.Semaphore(64)

    async def probe(ip):
        async with sem:
            return ip if await _port_open(ip, ADB_TCP_PORT) else None

    for prefix in _search_prefixes(old_ip):
        candidates = [f"{prefix}{n}" for n in range(1, 255) if f"{prefix}{n}" not in own and f"{prefix}{n}" != old_ip]
        found = [ip for ip in await asyncio.gather(*(probe(ip) for ip in candidates)) if ip]
        for ip in found:
            wserial = f"{ip}:{ADB_TCP_PORT}"
            await _adb(adb, "connect", wserial, timeout=6)
            devs = await _adb_devices(adb)
            ok = devs.get(wserial) == "device"
            if ok and serial:
                _, got = await _adb(adb, "-s", wserial, "shell", "getprop ro.serialno", timeout=6)
                ok = got.strip() == serial
            if ok:
                return ip
            await _adb(adb, "disconnect", wserial)  # not our phone - leave it alone
    return None


async def _adb(adb, *args, timeout=15):
    extra = {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW
    proc = await asyncio.create_subprocess_exec(
        adb, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **extra)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "timeout"
    return proc.returncode, out.decode(errors="replace").strip()


_OTHER_DEVICES = {}  # adb serial -> its ro.serialno (or "?"), so each phone is only asked once


async def _is_dashboard_phone(adb, serial, st, phone_serial):
    """True only for the dashboard phone. adb's serial is normally the phone's own serial number; if it isn't,
    ask the phone once (reading a property changes nothing on it). Unauthorised phones can't be asked: if the
    serial doesn't match, they're treated as someone else's and ignored."""
    if serial == phone_serial:
        return True
    if st != "device":  # not authorised yet: can't ask it - not ours (ask again once it's authorised)
        if serial not in _OTHER_DEVICES:
            _OTHER_DEVICES[serial] = None
            log("[USB] another device is plugged in (not authorised) - not the dashboard phone, so leaving it alone")
        return False
    if not _OTHER_DEVICES.get(serial):
        _, out = await _adb(adb, "-s", serial, "shell", "getprop ro.serialno; getprop ro.product.model", timeout=6)
        parts = out.split()
        _OTHER_DEVICES[serial] = parts[0] if parts else "?"
        if _OTHER_DEVICES[serial] != phone_serial:
            model = " ".join(parts[1:])[:40] or "unknown model"
            log(f"[USB] another device is plugged in ({model}) - not the dashboard phone, so leaving it alone")
    return _OTHER_DEVICES[serial] == phone_serial


async def _adb_devices(adb):
    _, out = await _adb(adb, "devices")
    found, listing = {}, False
    for line in out.splitlines():
        if line.startswith("List of devices"):
            listing = True   # anything before this is adb starting up ("* daemon not running; starting now...")
            continue
        parts = line.split()
        if listing and len(parts) >= 2 and not line.startswith("*"):
            found[parts[0]] = parts[1]  # serial -> device / unauthorized / offline
    return found


# ---- the phone app (TheDeskBoard.apk): a full-screen Android app that shows this dashboard. When a phone is plugged
# in, the laptop asks whether to use it as the DeskBoard; on Yes it installs the app over adb and opens it. Later
# versions of the app come with laptop updates and are installed on the phone quietly.
APK_FILE = HERE / "TheDeskBoard.apk"
APK_INFO = HERE / "TheDeskBoard-apk.txt"   # versionCode=... of the bundled phone app (it has its own version)
APK_PKG = "com.mohamedazri.deskboard"
APK_ACTIVITY = APK_PKG + "/.MainActivity"
PHONE_APP = {"asking": set(), "busy": set(), "next": {}, "has": {}, "launched": {}, "failed": {}, "told": set()}
_APK_SHA = {"mtime": None, "sha": None}


def _apk_sha():
    """sha256 of the app bundled with the laptop app (None if this copy has no phone app)."""
    try:
        mtime = APK_FILE.stat().st_mtime
    except OSError:
        return None
    if mtime != _APK_SHA["mtime"]:
        _APK_SHA.update(mtime=mtime, sha=hashlib.sha256(APK_FILE.read_bytes()).hexdigest())
    return _APK_SHA["sha"]


def _apk_code():
    """The bundled phone app's version number, or None (older copies have no info file: then files are compared)."""
    try:
        m = re.search(r"versionCode=(\d+)", APK_INFO.read_text(encoding="utf-8"))
        return int(m.group(1)) if m else None
    except Exception:
        return None


def _phone_data():
    try:
        data = json.loads(PHONE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _phone_forget(*keys):
    data = _phone_data()
    for k in keys:
        data.pop(k, None)
    try:
        PHONE_FILE.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def ask_yes_no(text, title="The DeskBoard"):
    """A Windows Yes/No question in front of everything. True / False, or None where it can't ask (not Windows)."""
    if os.name != "nt":
        return None
    try:   # MB_YESNO | MB_ICONQUESTION | MB_SETFOREGROUND | MB_TOPMOST; 6 = Yes
        return ctypes.windll.user32.MessageBoxW(None, text, title, 0x4 | 0x20 | 0x10000 | 0x40000) == 6
    except Exception:
        return None


def _phone_url():
    return f"http://localhost:{PORT}/?key={KEY}"


async def offer_new_phone(adb, serial, phone_sn, ip):
    """A phone nobody has chosen yet is plugged in: ask before it becomes the dashboard phone."""
    try:
        _, out = await _adb(adb, "-s", serial, "shell", "getprop ro.product.manufacturer; getprop ro.product.model", timeout=8)
        name = " ".join(w.capitalize() if w.islower() else w for w in out.split())[:60] or "Android phone"
        log(f"[phone] new phone plugged in ({name}) - asking on the laptop whether to use it")
        ok = await asyncio.to_thread(ask_yes_no,
            f"Use this phone as your DeskBoard?\n\n{name}\n\n"
            "Yes: it becomes the dashboard phone and The DeskBoard app is installed on it "
            "(full screen, the screen stays on, opens by itself).\n\n"
            "No: leave this phone alone.")
        if ok is False:
            declined = [d for d in _phone_data().get("declined", []) if isinstance(d, str)]
            _update_phone_file(declined=(declined + [phone_sn])[-10:])
            log(f"[phone] not using {name} - it's left alone (tray icon > Set up phone app to ask again)")
            return
        _update_phone_file(ip=ip, serial=phone_sn, app="yes", app_installed=False)
        log(f"[phone] {name} is now the dashboard phone - other phones plugged in later are left alone")
    finally:
        PHONE_APP["asking"].discard(serial)


async def _install_apk(adb, serial):
    want = _apk_sha()
    log("[phone app] installing The DeskBoard app on the phone (if the phone shows a Play Protect message, "
        "choose Install anyway / More details > Install)")
    _, out = await _adb(adb, "-s", serial, "install", "-r", str(APK_FILE), timeout=240)
    if "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in out or "signatures do not match" in out:
        log("[phone app] the app on the phone was signed differently - reinstalling it (its page settings reset)")
        await _adb(adb, "-s", serial, "uninstall", APK_PKG, timeout=60)
        _, out = await _adb(adb, "-s", serial, "install", str(APK_FILE), timeout=240)
    if "Success" not in out:
        PHONE_APP["failed"]["phone"] = want   # don't retry this same file again and again
        hint = (" - the phone already has a newer version" if "VERSION_DOWNGRADE" in out else
                " - check the phone's screen" if out == "timeout" else "")
        log(f"[phone app] couldn't install it{hint}: {out.strip()[-200:]}")
        return False
    _update_phone_file(app="yes", app_installed=True)
    log("[phone app] installed")
    return True


async def _phone_app_step(adb, serial, usb):
    want = _apk_sha()
    code, out = await _adb(adb, "-s", serial, "shell",
                           f'p=$(pm path {APK_PKG} 2>/dev/null | head -n 1); p=${{p#package:}}; '
                           f'if [ -n "$p" ]; then echo INSTALLED; sha256sum "$p" 2>/dev/null; '
                           f'dumpsys package {APK_PKG} | grep -m1 -o "versionCode=[0-9]*"; fi', timeout=20)
    if code == 124:
        return
    installed = "INSTALLED" in out
    m = re.search(r"\b([0-9a-f]{64})\b", out)
    have = m.group(1) if m else None
    m = re.search(r"versionCode=(\d+)", out)
    have_code, want_code = (int(m.group(1)) if m else None), _apk_code()
    # newer phone app? By version number when both are known (a laptop-only update leaves the phone alone);
    # otherwise by comparing the files, as before
    newer = (want_code > have_code) if (want_code is not None and have_code is not None) else (bool(have) and have != want)
    data = _phone_data()
    just_installed = False
    if want and not installed:
        if data.get("app") == "no" or not usb or PHONE_APP["failed"].get("phone") == want:
            pass   # declined, or not plugged in (only ask while the phone is on the cable), or it failed already
        else:
            if data.get("app") != "yes" or data.get("app_installed"):   # never asked, or removed from the phone since
                log("[phone app] the phone doesn't have the app - asking on the laptop")
                ok = await asyncio.to_thread(ask_yes_no,
                    "Install The DeskBoard app on your phone?\n\n"
                    "It shows the dashboard full screen, keeps the screen on and opens by itself when the phone "
                    "connects - no Chrome bars or tabs.\n\nNo: keep using the dashboard in Chrome.")
                if ok is False:
                    _update_phone_file(app="no")
                    log("[phone app] not installing the app (tray icon > Set up phone app to ask again)")
                    return
            installed = just_installed = await _install_apk(adb, serial)
    elif want and newer and PHONE_APP["failed"].get("phone") != want:
        log("[phone app] a newer phone app came with this laptop version - updating it on the phone")
        just_installed = await _install_apk(adb, serial)
    elif installed and not data.get("app_installed"):
        _update_phone_file(app="yes", app_installed=True)
    PHONE_APP["has"]["phone"] = installed
    if installed and not PHONE_APP.get("tidied"):
        await _tidy_phone(adb, serial)
    boot = _phone_data().get("boot")
    if installed:
        # open the app once per phone start (and after installing/updating it); later it stays open by itself
        if just_installed or PHONE_APP["launched"].get("phone", "never") != boot:
            code, out = await _adb(adb, "-s", serial, "shell", "am", "start", "-n", APK_ACTIVITY, "-d", f"'{_phone_url()}'")
            if code == 0 and "Error" not in out:
                PHONE_APP["launched"]["phone"] = boot
                log("[phone app] opened the app on the phone")
    elif not APP_FLAG.exists() and PHONE_APP["launched"].get("phone", "never") != boot:
        await _adb(adb, "-s", serial, "shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", f"'{_phone_url()}'")
        PHONE_APP["launched"]["phone"] = boot   # opened in Chrome


async def _tidy_phone(adb, serial):
    """Once the phone app is in: keep Android's battery saver from freezing it, and remove the old Chrome
    home-screen copy of the dashboard (a WebAPK for http://localhost:8765/) - the app replaces it."""
    PHONE_APP["tidied"] = True
    code, out = await _adb(adb, "-s", serial, "shell", "dumpsys", "deviceidle", "whitelist", f"+{APK_PKG}", timeout=10)
    if code == 0 and "Added" in out and not _phone_data().get("battery_ok"):
        _update_phone_file(battery_ok=True)
        log("[phone app] battery saver won't pause the app any more")
    # which app opens the dashboard's address? If it's a Chrome WebAPK, that's the old installed copy
    _, out = await _adb(adb, "-s", serial, "shell", "cmd", "package", "resolve-activity", "--brief",
                        "-a", "android.intent.action.VIEW", "-d", f"http://localhost:{PORT}/", timeout=10)
    m = re.search(r"\b(org\.chromium\.webapk\.[A-Za-z0-9_.]+)/", out)
    if m:
        _, res = await _adb(adb, "-s", serial, "uninstall", m.group(1), timeout=60)
        log(f"[phone app] removed the old Chrome copy of the dashboard from the phone ({'done' if 'Success' in res else res[-80:]})")


async def phone_app_task(adb, serial, usb):
    try:
        await _phone_app_step(adb, serial, usb)
    except Exception as exc:
        log(f"[phone app] {exc.__class__.__name__}: {exc}")
    finally:
        PHONE_APP["busy"].discard("phone")


async def usb_loop():
    """Keeps 'adb reverse' active so the phone can open http://localhost:8765 - over the USB cable,
    or over Wi-Fi (wireless ADB) when unplugged. Wireless mode is switched on automatically whenever
    the phone is plugged in, and stays on until the phone restarts."""
    adb = find_adb()
    if not adb:
        adb = await download_adb()
    if not adb:
        log("[USB] adb.exe not found - USB mode off. Put the platform-tools folder inside this folder.")
        return
    log(f"[USB] using {adb}")
    phone_ip = _load_phone_ip()
    phone_serial = _load_phone_serial()
    last, next_wifi_try, next_search = None, 0.0, 0.0
    lost_note, search_gap = None, SEARCH_EVERY
    was_linked = False
    while True:
        if not Path(adb).is_file():  # folder was moved - look again
            found = find_adb()
            if found and found != adb:
                adb = found
                log(f"[USB] adb moved - now using {adb}")
        links, notes, any_serial = [], [], None
        phone_serial = _load_phone_serial()   # may have been chosen on the laptop (Yes) or reset from the tray menu
        try:
            devs = await _adb_devices(adb)

            # ---- USB cable - ONLY the dashboard phone (serial saved in phone.json). Any other phone plugged
            # into the laptop is left alone: no wireless debugging switched on, no port forwarding.
            seen = _adb_seen(devs)
            if seen != ADB_NOW.get("seen"):
                ADB_NOW["seen"] = seen
                log(f"[USB] adb sees: {seen}")
            for serial, st in devs.items():
                if not _is_usb_serial(serial):
                    continue  # that's a Wi-Fi connection
                if phone_serial and not await _is_dashboard_phone(adb, serial, st, phone_serial):
                    continue
                if st == "unauthorized":
                    notes.append("tap Allow on the phone")
                    continue
                if st != "device":
                    continue
                # learn the phone's current Wi-Fi address
                _, out = await _adb(adb, "-s", serial, "shell", "ip -f inet addr show wlan0")
                m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", out)
                if not phone_serial:  # no dashboard phone chosen yet: ask on the laptop whether to use this one
                    _, sn = await _adb(adb, "-s", serial, "shell", "getprop ro.serialno")
                    sn = sn.strip()
                    if not re.fullmatch(r"[A-Za-z0-9]{6,32}", sn):
                        continue
                    if sn in _phone_data().get("declined", []):
                        if serial not in PHONE_APP["told"]:
                            PHONE_APP["told"].add(serial)
                            log("[USB] a phone you said No to is plugged in - leaving it alone")
                        continue
                    if serial not in PHONE_APP["asking"]:
                        PHONE_APP["asking"].add(serial)
                        asyncio.create_task(offer_new_phone(adb, serial, sn, m.group(1) if m else phone_ip))
                    notes.append("answer the question on the laptop")
                    continue
                if m and m.group(1) != phone_ip:
                    phone_ip = m.group(1)
                    _save_phone_ip(phone_ip, phone_serial)
                    log(f"[Wi-Fi] phone's Wi-Fi address is {phone_ip}")
                # switch on wireless ADB (lasts until the phone restarts)
                if phone_ip:
                    _, port = await _adb(adb, "-s", serial, "shell", "getprop service.adb.tcp.port")
                    if port.strip() != str(ADB_TCP_PORT):
                        await _adb(adb, "-s", serial, "tcpip", str(ADB_TCP_PORT))
                        log("[Wi-Fi] wireless mode switched on (stays on until the phone restarts)")
                        next_wifi_try = 0.0
                        await asyncio.sleep(3)
                code, _ = await _adb(adb, "-s", serial, "reverse", f"tcp:{PORT}", f"tcp:{PORT}")
                if code == 0:
                    links.append("USB")
                    any_serial = any_serial or serial

            # ---- Wi-Fi (wireless ADB)
            if phone_ip:
                wserial = f"{phone_ip}:{ADB_TCP_PORT}"
                if devs.get(wserial) != "device" and time.monotonic() >= next_wifi_try:
                    if wserial in devs:
                        await _adb(adb, "disconnect", wserial)  # clear a stale/offline entry
                    await _adb(adb, "connect", wserial, timeout=6)
                    devs = await _adb_devices(adb)
                    if devs.get(wserial) != "device":
                        next_wifi_try = time.monotonic() + 15  # phone away/asleep - don't hammer it
                        if not links and time.monotonic() >= next_search:
                            next_search = time.monotonic() + search_gap
                            search_gap = min(search_gap * 2, 600)  # phone out of the house: back off to 10 min
                            log(f"[Wi-Fi] phone not answering at {phone_ip} - searching the home network...")
                            new_ip = await find_phone_on_network(adb, phone_ip, phone_serial)
                            if new_ip:
                                await _adb(adb, "disconnect", wserial)
                                phone_ip, wserial = new_ip, f"{new_ip}:{ADB_TCP_PORT}"
                                _save_phone_ip(phone_ip, phone_serial)
                                log(f"[Wi-Fi] found the phone at its new address {phone_ip}")
                                lost_note = None
                                devs = await _adb_devices(adb)
                            else:
                                lost_note = ("phone not found on Wi-Fi - if it restarted, plug in USB once "
                                             "to switch wireless back on")
                if devs.get(wserial) == "device":
                    code, _ = await _adb(adb, "-s", wserial, "reverse", f"tcp:{PORT}", f"tcp:{PORT}")
                    if code == 0:
                        links.append("Wi-Fi")
                        any_serial = any_serial or wserial
                elif devs.get(wserial) == "unauthorized":
                    notes.append("tap Allow on the phone for Wi-Fi")

            ADB_NOW.update(adb=adb, serial=any_serial)
            if links:
                lost_note, search_gap, next_search = None, SEARCH_EVERY, 0.0
                if not was_linked:
                    try:
                        await check_phone_restart(adb, any_serial)
                    except Exception:
                        pass
                # phone app: install / update / open it (or open the page in Chrome) - in the background
                # (one dashboard phone, so it's tracked as "phone" whether it's on the cable or Wi-Fi)
                if ("phone" not in PHONE_APP["busy"] and phone_serial
                        and time.monotonic() >= PHONE_APP["next"].get("phone", 0.0)):
                    PHONE_APP["busy"].add("phone")
                    PHONE_APP["next"]["phone"] = time.monotonic() + 60
                    asyncio.create_task(phone_app_task(adb, any_serial, "USB" in links))
                msg = "phone connected via " + " + ".join(links)
                state["link"] = {"usb": "USB" in links, "wifi": "Wi-Fi" in links}
            else:
                state["link"] = {"usb": False, "wifi": False}
                msg = "waiting for phone (" + ("; ".join(notes) if notes else lost_note or
                      "plug in USB" + (f", or Wi-Fi at {phone_ip}" if phone_ip else "")) + ")"
            was_linked = bool(links)
        except Exception as exc:
            msg = f"adb error: {exc}"
        if msg != last:
            log(f"[USB] {msg}")
            last = msg
        await asyncio.sleep(4)


REMOTE = {"ip": None}
POWER = {"pending": None}


async def api_power(request):
    """Sleep / shut down (30 s delay, cancellable) / cancel. Asked from the phone with a confirm step."""
    name = request.match_info["name"]
    if name != "cancel" and not allowed("power"):  # cancelling a shutdown always works
        return web.json_response({"ok": False, "error": "Sleep & Shut down are off in Settings"}, status=403)
    if os.name != "nt":
        return web.json_response({"ok": False, "error": "Windows only"}, status=503)
    flags = {"creationflags": 0x08000000}
    try:
        if name == "shutdown":
            await asyncio.create_subprocess_exec("shutdown", "/s", "/t", "30", "/c",
                                                  "Shutting down in 30 seconds (from your phone).", **flags)
            POWER["pending"] = time.time() + 30
        elif name == "cancel":
            await asyncio.create_subprocess_exec("shutdown", "/a", **flags)
            POWER["pending"] = None
        elif name == "sleep":
            import ctypes
            # SetSuspendState(hibernate=False, force=False, disableWakeEvents=False): normal sleep
            asyncio.get_running_loop().call_later(1.0, lambda: ctypes.windll.powrprof.SetSuspendState(False, False, False))
        else:
            return web.json_response({"ok": False, "error": "Unknown"}, status=404)
        log(f"[power] {name} (from {'remote' if _local_port(request) == REMOTE_PORT else 'phone'})")
        return web.json_response({"ok": True})
    except Exception as exc:
        log(f"[power] {name} failed: {exc}")
        return web.json_response({"ok": False, "error": "Windows didn't allow that"}, status=500)


# ---- unlock alert: a push notification to your phone (ntfy app) whenever the laptop is unlocked
ALERTS = {"was_locked": None}


def alert_topic():
    """A long random topic name acts as the password for your alerts; made once, kept in alerts.json."""
    f = HERE / "alerts.json"
    try:
        cfg = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    if not cfg.get("topic"):
        cfg = {"topic": "dd-" + secrets.token_urlsafe(18).replace("_", "x").replace("-", "y"), "unlock_alert": True}
        f.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


async def alerts_loop():
    async with ClientSession(timeout=ClientTimeout(total=10)) as http:
        while True:
            await asyncio.sleep(3)
            locked = (state.get("system") or {}).get("locked")
            if locked is None:
                continue
            was = ALERTS["was_locked"]
            ALERTS["was_locked"] = locked
            if was is True and locked is False:
                cfg = alert_topic()
                if not cfg.get("unlock_alert", True):
                    continue
                when = time.strftime("%I:%M %p").lstrip("0")
                try:
                    await http.post(f"https://ntfy.sh/{cfg['topic']}", data=f"Your laptop was unlocked at {when}.".encode(),
                                    headers={"Title": "Laptop unlocked", "Tags": "unlock", "Priority": "high"})
                    log("[alerts] unlock alert sent")
                except Exception as exc:
                    log(f"[alerts] couldn't send ({exc.__class__.__name__})")


async def api_alerts(request):
    cfg = alert_topic()
    if request.method == "POST":
        try:
            on = bool((await request.json()).get("on"))
        except Exception:
            return web.json_response({"ok": False}, status=400)
        cfg["unlock_alert"] = on
        (HERE / "alerts.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        log(f"[alerts] unlock alert {'on' if on else 'off'}")
    return web.json_response({"ok": True, "topic": cfg["topic"], "on": cfg.get("unlock_alert", True)})


# ---- Peek: a screenshot of the laptop screen, on request. The laptop shows a small notice each time.
def _peek_notice():
    """A small 'screen viewed from your phone' message for 3 s in the corner of the laptop screen."""
    import threading

    def run():
        try:
            import tkinter as tk
            w = tk.Tk()
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.attributes("-alpha", 0.92)
            w.configure(bg="#111317")
            tk.Label(w, text="\U0001F4F1  Screen viewed from your phone", fg="#F2F4F7", bg="#111317",
                     font=("Segoe UI", 11), padx=16, pady=10).pack()
            w.update_idletasks()
            x = w.winfo_screenwidth() - w.winfo_width() - 24
            w.geometry(f"+{x}+24")
            w.after(3000, w.destroy)
            w.mainloop()
        except Exception:
            try:  # no tkinter: fall back to a standard Windows message that closes itself after 3 s
                import ctypes
                ctypes.windll.user32.MessageBoxTimeoutW(None, "Screen viewed from your phone", "The DeskBoard", 0x40040, 0, 3000)
            except Exception:
                pass
    threading.Thread(target=run, daemon=True).start()


_last_notice = {"t": 0.0}


def _grab_jpeg(width):
    from PIL import ImageGrab
    import io
    img = ImageGrab.grab(all_screens=False)
    if img.width > width:
        img = img.resize((width, round(img.height * width / img.width)))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=62, optimize=True)
    return buf.getvalue()


async def api_peek(request):
    if not allowed("peek"):
        return web.json_response({"ok": False, "error": "Peek is off in Settings"}, status=403)
    if os.name != "nt":
        return web.json_response({"ok": False, "error": "Windows only"}, status=503)
    if is_locked():
        return web.json_response({"ok": False, "error": "The laptop is locked - nothing to show"}, status=409)
    if screen_is_off():
        return web.json_response({"ok": False, "error": "The laptop screen is off or the lid is closed"}, status=409)
    try:
        width = max(480, min(1600, int(request.query.get("w", 1280))))
    except ValueError:
        width = 1280
    try:
        data = await asyncio.get_running_loop().run_in_executor(None, _grab_jpeg, width)
    except Exception as exc:
        log(f"[peek] failed: {exc}")
        return web.json_response({"ok": False, "error": "Couldn't capture the screen"}, status=500)
    if time.time() - _last_notice["t"] > 20:  # once per viewing session, not on every auto-refresh
        _last_notice["t"] = time.time()
        _peek_notice()
        log(f"[peek] screen viewed (from {'remote' if _local_port(request) == REMOTE_PORT else 'phone'})")
    return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "no-store"})


async def api_action(request):
    name = request.match_info["name"]
    if os.name != "nt":
        return web.json_response({"ok": False, "error": "Windows only"}, status=503)
    try:
        do_action(name)  # all instant calls; volume ones are handed to the audio thread
        log(f"[control] {name}")
        return web.json_response({"ok": True})
    except Exception as exc:
        log(f"[control] {name} failed: {exc}")
        return web.json_response({"ok": False, "error": str(exc)}, status=500)


async def api_volume(request):
    try:
        body = await request.json()
        level = float(body["level"])
    except Exception:
        return web.json_response({"ok": False, "error": "send {\"level\": 0-100}"}, status=400)
    if not HAVE_VOLUME:
        return web.json_response({"ok": False, "error": "pycaw not installed"}, status=503)
    try:
        # 0% also mutes: on some devices (Bluetooth, HDMI, some speakers) the lowest level still lets sound through
        await audio_async(set_volume, level, level <= 0)
        state["volume"] = await audio_async(read_volume)
        return web.json_response({"ok": True})
    except Exception as exc:
        log(f"[control] volume failed: {exc}")
        return web.json_response({"ok": False, "error": str(exc)}, status=500)


async def api_launch(request):
    items = load_shortcuts()
    try:
        item = items[int(request.match_info["idx"])]
    except Exception:
        return web.json_response({"ok": False, "error": "no such shortcut"}, status=404)
    if item["target"] == "games:":
        return web.json_response({"ok": True, "popup": "games"})
    try:
        target = resolve_target(item["target"])
        await asyncio.get_running_loop().run_in_executor(None, os.startfile, target)
        log(f"[shortcut] opened {item['name']}")
        return web.json_response({"ok": True})
    except Exception as exc:
        log(f"[shortcut] {item['name']} failed: {exc}")
        return web.json_response({"ok": False, "error": f"Couldn't open {item['name']}"}, status=500)


async def api_icon(request):
    kind, idx = request.match_info["kind"], request.match_info["idx"]
    try:
        path = ICONS[kind][int(idx)]
    except Exception:
        raise web.HTTPNotFound()
    ctype = "image/jpeg" if str(path).lower().endswith(".jpg") else "image/png"
    return web.FileResponse(path, headers={"Content-Type": ctype, "Cache-Control": "private, max-age=604800"})


async def api_game(request):
    try:
        game = GAMES[int(request.match_info["idx"])]
    except Exception:
        return web.json_response({"ok": False, "error": "no such game"}, status=404)
    try:
        target = resolve_target(game["target"])
        await asyncio.get_running_loop().run_in_executor(None, os.startfile, target)
        log(f"[games] launched {game['name']}")
        return web.json_response({"ok": True})
    except Exception as exc:
        log(f"[games] {game['name']} failed: {exc}")
        return web.json_response({"ok": False, "error": f"Couldn't start {game['name']}"}, status=500)


_LAPTOP_IP = {"for": None, "ip": None, "at": 0.0}


def laptop_ip_for(phone_ip):
    """Cached for 30 s - looking up the laptop's own addresses can be slow on Windows."""
    c = _LAPTOP_IP
    if c["for"] == phone_ip and time.monotonic() - c["at"] < 30:
        return c["ip"]
    ip = _laptop_ip_for(phone_ip)
    c.update({"for": phone_ip, "ip": ip, "at": time.monotonic()})
    return ip


def _laptop_ip_for(phone_ip):
    """The laptop's address on the same network as the phone (falls back to the default route)."""
    if phone_ip:
        prefix = phone_ip.rsplit(".", 1)[0] + "."
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip.startswith(prefix):
                    return ip
        except Exception:
            pass
        ip = lan_ip()
        if ip.startswith(prefix):
            return ip
    return None


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent; just picks the Wi-Fi interface
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


async def status_loop():
    """Log whenever a data source changes state, so dashboard.log shows what's working."""
    last = {}
    while True:
        for name, value in state["status"].items():
            if value != "starting" and last.get(name) != value:
                log(f"[{name}] {value}")
                last[name] = value
        await asyncio.sleep(2)


# ---- updates: "Check for updates" asks GitHub for the newest release of UPDATE_REPO; "Update now" downloads its
# TheDeskBoard.zip, checks GitHub's sha256 fingerprint, backs up the current app files and swaps them in, then
# restarts. Only the app's own files are replaced - settings, keys, logins, to-dos and logs are never touched.
UPDATE_FILES = ("server.py", "dashboard.html", "sw.js", "requirements.txt", "icon-192.png", "icon-512.png",
                "Start Dashboard.bat", "Start Hidden.vbs", "Stop Dashboard.bat", "Enable Autostart.vbs", "Disable Autostart.vbs",
                "Setup.bat", "TheDeskBoard.apk", "TheDeskBoard-apk.txt")
UPDATE_ASSET = "TheDeskBoard-Setup.exe" if FROZEN else "TheDeskBoard.zip"   # the app updates with the installer
UPDATE_LOG = HERE / "update.json"   # what the last update replaced (for "Go back")
UPD = {"latest": None, "notes": "", "url": None, "digest": None, "page": None, "checked": 0.0, "error": None, "busy": None}


def _ver(text):
    m = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.(\d+))?", str(text or "").strip())
    return tuple(int(x or 0) for x in m.groups()) if m else None


def _last_update(refresh=False):
    if refresh or "last" not in UPD:
        try:
            j = json.loads(UPDATE_LOG.read_text(encoding="utf-8"))
            UPD["last"] = j if (HERE / j["backup"]).is_dir() else None
        except Exception:
            UPD["last"] = None
    return UPD["last"]


def update_public():
    newer = bool(UPD["latest"] and _ver(UPD["latest"]) and _ver(UPD["latest"]) > _ver(APP_VERSION))
    last = _last_update()
    return {"current": APP_VERSION, "latest": UPD["latest"], "available": newer, "notes": UPD["notes"] if newer else "",
            "page": UPD["page"], "checked": UPD["checked"], "error": UPD["error"], "busy": UPD["busy"],
            "can_install": newer and bool(UPD["url"] and UPD["digest"]),
            "back_to": last["from"] if last and last.get("to") == APP_VERSION and not FROZEN else None,
            "app": FROZEN}


async def check_update():
    """Ask GitHub for the newest release. Only reads - nothing is downloaded here."""
    UPD["checked"] = time.time()
    try:
        async with HTTP["session"].get(f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest",
                                       headers={"Accept": "application/vnd.github+json", "User-Agent": "TheDeskBoard"}) as r:
            if r.status == 404:
                raise RuntimeError("no releases published yet")
            if r.status != 200:
                raise RuntimeError(f"GitHub answered {r.status}")
            j = await r.json()
        tag = str(j.get("tag_name") or "")
        if not _ver(tag):
            raise RuntimeError(f"latest release has an odd version ({tag[:20]})")
        asset = next((a for a in j.get("assets") or [] if a.get("name") == UPDATE_ASSET), None)
        digest = str((asset or {}).get("digest") or "")
        UPD.update(latest=tag.lstrip("v"), notes=str(j.get("body") or "")[:4000], page=j.get("html_url"),
                   url=(asset or {}).get("browser_download_url"),
                   digest=digest[7:].lower() if digest.startswith("sha256:") else None, error=None)
        if _ver(tag) > _ver(APP_VERSION):
            if TRAY.get("icon") and UPD.get("notified") != tag:   # the Windows app: a notification by the clock too
                UPD["notified"] = tag
                try:
                    TRAY["icon"].notify(f"v{UPD['latest']} is available. On the phone: Settings > Updates > Update now.",
                                        "The DeskBoard update")
                except Exception:
                    pass
            log(f"[update] v{UPD['latest']} is available (this is v{APP_VERSION})"
                + ("" if UPD["url"] and UPD["digest"] else f" - but it has no {UPDATE_ASSET} with a fingerprint, so it can't install by itself"))
    except Exception as exc:
        UPD["error"] = str(exc)[:160] or exc.__class__.__name__
        log(f"[update] check failed: {UPD['error']}")
    state["update_tick"] = time.time()   # makes the phone get the new update info


async def update_loop():
    await asyncio.sleep(90)   # let everything else start first
    while True:
        if SETTINGS.get("update_check", True):
            await check_update()
        await asyncio.sleep(24 * 3600)


def _restart_soon():
    """Start a fresh copy that waits for this one to exit, then exit (like Stop + Start)."""
    args = ([sys.executable] if FROZEN else [sys.executable, str(HERE / "server.py")]) + ["--after", str(os.getpid())]
    flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, cwd=str(HERE), creationflags=flags, close_fds=True)
    _exit_soon()


def _exit_soon():
    def bye():
        time.sleep(1.0)   # let the phone get its answer first
        try:
            release_all_game_keys()
        except Exception:
            pass
        os._exit(0)
    threading.Thread(target=bye, daemon=True).start()


def _swap_in(files, backup_dir, label):
    """Back up the current versions of `files` (name -> bytes), then replace them one by one (each swap is atomic)."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    for name in UPDATE_FILES:
        if (HERE / name).exists():
            shutil.copy2(HERE / name, backup_dir / name)
    for name, data in files.items():
        tmp = HERE / (name + ".new")
        tmp.write_bytes(data)
        os.replace(tmp, HERE / name)
    log(f"[update] {label}: replaced {len(files)} files; old ones in {backup_dir.relative_to(HERE)}")


async def _pip_install(req_bytes):
    tmp = HERE / "requirements.update.txt"
    tmp.write_bytes(req_bytes)
    try:
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "pip", "install", "-q", "-r", str(tmp),
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                    creationflags=0x08000000 if os.name == "nt" else 0)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=600)
        if proc.returncode != 0:
            raise RuntimeError("installing the new packages failed: " + out.decode(errors="replace")[-300:])
    finally:
        try:
            tmp.unlink()
        except Exception:
            pass


async def install_update_app(url, want, ver):
    """The .exe version: download the new installer, check its fingerprint, run it quietly, then exit
    (the installer replaces the program files and starts the new version)."""
    UPD["busy"] = "Downloading..."; state["update_tick"] = time.time()
    async with HTTP["session"].get(url, timeout=ClientTimeout(total=600), headers={"User-Agent": "TheDeskBoard"}) as r:
        if r.status != 200:
            raise RuntimeError(f"download failed ({r.status})")
        data = await read_capped(r, 300 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != want:
        raise RuntimeError("the download doesn't match GitHub's fingerprint - refused, nothing changed")
    folder = HERE / "_update"
    folder.mkdir(exist_ok=True)
    setup = folder / f"TheDeskBoard-Setup-{ver}.exe"
    setup.write_bytes(data)
    log(f"[update] running the v{ver} installer")
    flags = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/DIR={HERE}"],
                     cwd=str(folder), creationflags=flags, close_fds=True)
    UPD["busy"] = "Installing..."; state["update_tick"] = time.time()
    _exit_soon()


async def install_update():
    url, want, ver = UPD["url"], UPD["digest"], UPD["latest"]
    if not (url and want and ver and _ver(ver) > _ver(APP_VERSION)):
        raise RuntimeError("no update to install - check again first")
    if FROZEN:
        await install_update_app(url, want, ver)
        return
    UPD["busy"] = "Downloading..."; state["update_tick"] = time.time()
    async with HTTP["session"].get(url, timeout=ClientTimeout(total=120), headers={"User-Agent": "TheDeskBoard"}) as r:
        if r.status != 200:
            raise RuntimeError(f"download failed ({r.status})")
        data = await read_capped(r, 30 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != want:
        raise RuntimeError("the download doesn't match GitHub's fingerprint - refused, nothing changed")
    UPD["busy"] = "Checking files..."; state["update_tick"] = time.time()
    files = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            parts = info.filename.replace("\\", "/").split("/")
            name = parts[-1]
            if info.is_dir() or ".." in parts or info.filename.startswith("/") or name not in UPDATE_FILES:
                continue   # only the app's own files, never anything else
            if info.file_size > 10 * 1024 * 1024:
                raise RuntimeError(f"{name} is too big - refused")
            files[name] = z.read(info)
    if "server.py" not in files or "dashboard.html" not in files:
        raise RuntimeError("the download is missing server.py or dashboard.html - refused")
    try:
        compile(files["server.py"], "server.py", "exec")   # a broken file would leave you with no dashboard
    except SyntaxError as exc:
        raise RuntimeError(f"the new server.py has an error (line {exc.lineno}) - refused") from None
    if b"APP_VERSION" not in files["server.py"]:
        raise RuntimeError("the new server.py has no version - refused")
    if "requirements.txt" in files and (not (HERE / "requirements.txt").exists()
                                        or files["requirements.txt"] != (HERE / "requirements.txt").read_bytes()):
        UPD["busy"] = "Installing new packages..."; state["update_tick"] = time.time()
        await _pip_install(files["requirements.txt"])   # before swapping: if this fails, nothing has changed
    backup = HERE / "_backups" / f"before-update-{APP_VERSION}"
    if backup.exists():
        backup = HERE / "_backups" / f"before-update-{APP_VERSION}-{int(time.time())}"
    _swap_in(files, backup, f"v{APP_VERSION} -> v{ver}")
    UPDATE_LOG.write_text(json.dumps({"from": APP_VERSION, "to": ver, "backup": str(backup.relative_to(HERE)),
                                      "at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
    _last_update(refresh=True)


async def api_update(request):
    """POST /api/update/check | install | rollback"""
    action = request.match_info["action"]
    if action != "check" and _local_port(request) == REMOTE_PORT:
        return web.json_response({"ok": False, "error": "Updates can't be installed through Remote mode"}, status=403)
    if UPD["busy"]:
        return web.json_response({"ok": False, "error": "Already busy: " + UPD["busy"]}, status=409)
    try:
        if action == "check":
            await check_update()
        elif action == "install":
            await install_update()
            if not FROZEN:   # the app version's installer restarts it
                UPD["busy"] = "Restarting..."; state["update_tick"] = time.time()
                _restart_soon()
        elif action == "rollback":
            last = _last_update()
            if FROZEN or not last or last.get("to") != APP_VERSION:
                raise RuntimeError("there's no earlier version to go back to")
            src = HERE / last["backup"]
            files = {n: (src / n).read_bytes() for n in UPDATE_FILES if (src / n).exists()}
            compile(files["server.py"], "server.py", "exec")
            _swap_in(files, HERE / "_backups" / f"before-rollback-{APP_VERSION}", f"back to v{last['from']}")
            UPDATE_LOG.unlink()
            _last_update(refresh=True)
            UPD["busy"] = "Restarting..."; state["update_tick"] = time.time()
            _restart_soon()
        else:
            raise web.HTTPNotFound()
    except web.HTTPException:
        raise
    except Exception as exc:
        UPD["busy"] = None; state["update_tick"] = time.time()
        log(f"[update] {action} failed: {exc}")
        return web.json_response({"ok": False, "error": str(exc)[:300], "update": update_public()}, status=500)
    if action == "check":
        UPD["busy"] = None
    return web.json_response({"ok": True, "update": update_public()})


async def start_background(app):
    asyncio.get_running_loop().set_exception_handler(_loop_exception)
    HTTP["session"] = ClientSession(timeout=ClientTimeout(total=10))
    start_display_watch()
    if steer_keys()["mode"] == "pad":
        pad_get()  # controller mode was on last time: plug the virtual controller back in
    app["tasks"] = [asyncio.create_task(c()) for c in (heartbeat_loop, input_log_loop, focus_loop, history_loop, today_loop, trakt_loop, system_loop, lhm_loop, media_loop, notif_loop, usb_loop, status_loop, controls_loop, net_loop, spotify_loop, brightness_loop, steering_loop, processes_loop, weather_loop, game_loop, github_loop, alerts_loop, update_loop, volume_watch_loop)]


async def stop_background(app):
    for task in app["tasks"]:
        task.cancel()
    if HTTP["session"]:
        await HTTP["session"].close()
    try:
        (HERE / "dashboard.pid").unlink()
    except Exception:
        pass


def say(text=""):
    try:
        print(text)
    except Exception:
        pass


def _listen_socket():
    """Windows: exclusive use (no other program can grab our port). Elsewhere: allow quick restarts."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt":
        sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    return sock


def port_in_use(port):
    with _listen_socket() as s:
        try:
            s.bind((HOST, port))
            return False
        except OSError:
            return True


def _wait_for_old_copy():
    """After an update, the new copy is started with --after <old pid>: wait until the old one has exited."""
    if "--after" not in sys.argv:
        return
    try:
        old = int(sys.argv[sys.argv.index("--after") + 1])
    except Exception:
        return
    for _ in range(100):   # up to ~20 s
        if not psutil.pid_exists(old) and not port_in_use(PORT):
            break
        time.sleep(0.2)
    log(f"[update] restarted - now v{APP_VERSION}")


# ---- the app version (TheDeskBoard.exe): icon by the clock instead of a console window
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "TheDeskBoard"
HELP_URL = "https://github.com/MohamedAzri20/the-deskboard#setup"


def _autostart_cmd():
    return f'"{sys.executable}" --autostart'


def autostart_on():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as k:
            return bool(winreg.QueryValueEx(k, AUTOSTART_NAME)[0])
    except Exception:
        return False


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, _autostart_cmd())
        else:
            try:
                winreg.DeleteValue(k, AUTOSTART_NAME)
            except FileNotFoundError:
                pass
    log(f"[app] start with Windows: {'on' if on else 'off'}")


def message_box(text, title="The DeskBoard"):
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)   # MB_ICONINFORMATION
    except Exception:
        pass


TRAY = {"icon": None}


def start_tray():
    """Tray icon menu: open, start with Windows, folder, log, help, quit. Only in the app version."""
    if not (FROZEN or "--tray" in sys.argv) or os.name != "nt":
        return
    try:
        import pystray
        from PIL import Image
    except Exception as exc:
        log(f"[app] no tray icon ({exc})")
        return
    import webbrowser

    def quit_app(icon, _item):
        log("[app] quit from the tray icon")
        icon.stop()
        try:
            release_all_game_keys()
        except Exception:
            pass
        os._exit(0)

    def toggle_autostart(_icon, _item):
        try:
            set_autostart(not autostart_on())
        except Exception as exc:
            log(f"[app] couldn't change start with Windows: {exc}")

    def setup_phone_app(_icon, _item):
        # forget earlier No answers: the next time the phone is plugged in (or right away, if it is), the laptop asks again
        _phone_forget("app", "app_installed", "declined")
        PHONE_APP["next"].clear()
        PHONE_APP["failed"].clear()
        PHONE_APP["told"].clear()
        log("[phone app] set up again from the tray menu")
        threading.Thread(target=message_box, args=(
            "Plug your phone into this laptop with the USB cable (USB debugging on) and unlock it.\n\n"
            "Within a minute the laptop asks whether to install The DeskBoard app on it.",), daemon=True).start()

    menu = pystray.Menu(
        pystray.MenuItem(f"The DeskBoard v{APP_VERSION}", None, enabled=False),
        pystray.MenuItem("Open on this laptop", lambda *_: webbrowser.open(f"http://localhost:{PORT}/?key={KEY}"), default=True),
        pystray.MenuItem("Start with Windows", toggle_autostart, checked=lambda _item: autostart_on()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open folder", lambda *_: os.startfile(str(HERE))),
        pystray.MenuItem("Open log", lambda *_: os.startfile(str(LOG_FILE))),
        pystray.MenuItem("Set up phone app", setup_phone_app),
        pystray.MenuItem("Phone setup help", lambda *_: webbrowser.open(HELP_URL)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", quit_app),
    )
    icon = pystray.Icon("TheDeskBoard", Image.open(HERE / "icon-192.png"), "The DeskBoard", menu)
    icon.run_detached()
    TRAY["icon"] = icon
    if FIRST_RUN:
        def welcome():
            time.sleep(2)
            try:
                icon.notify("Running. If Windows asks about the firewall, tick Private networks and Allow "
                            "(needed for Wi-Fi). Then plug in your Android phone (USB debugging on).", "The DeskBoard")
            except Exception:
                pass
        threading.Thread(target=welcome, daemon=True).start()
    log("[app] tray icon ready")


def main():
    install_crash_logging()
    _wait_for_old_copy()
    if port_in_use(PORT):
        log(f"already running (port {PORT} is in use) - not starting a second copy")
        say("The DeskBoard is already running. Use 'Stop Dashboard.bat' first if you want to restart it.")
        if FROZEN and "--autostart" not in sys.argv and "--after" not in sys.argv:
            message_box("The DeskBoard is already running - look for its icon by the clock (bottom right).")
        return
    (HERE / "dashboard.pid").write_text(str(os.getpid()), encoding="utf-8")
    app = web.Application(middlewares=[remote_guard, host_origin_guard, lan_guard, auth], client_max_size=8 * 1024 * 1024)  # signatures can be a few MB
    app.router.add_get("/", page)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/manifest.json", manifest)
    app.router.add_get("/sw.js", static_file("sw.js", "application/javascript"))
    app.router.add_get("/icon-192.png", static_file("icon-192.png", "image/png"))
    app.router.add_get("/icon-512.png", static_file("icon-512.png", "image/png"))
    app.router.add_get("/api/art", api_art)
    app.router.add_post("/api/media/{action}", api_media)
    app.router.add_post("/api/action/{name}", api_action)
    app.router.add_post("/api/volume", api_volume)
    app.router.add_post("/api/launch/{idx}", api_launch)
    app.router.add_post("/api/game/{idx}", api_game)
    app.router.add_get("/api/icon/{kind}/{idx}", api_icon)
    app.router.add_post("/api/spotify/{action}", api_spotify)
    app.router.add_get("/api/spotify-playlists", api_spotify_playlists)
    app.router.add_post("/api/spotify-playlist/{pid}/{action}", api_spotify_playlist_edit)
    app.router.add_get("/api/ws", api_ws)
    app.router.add_post("/api/brightness", api_brightness)
    app.router.add_post("/api/steer-keys", api_steer_keys)
    app.router.add_post("/api/speedtest", api_speedtest)
    app.router.add_post("/api/mic", api_mic)
    app.router.add_route("*", "/api/mixer", api_mixer)
    app.router.add_get("/api/history", api_history)
    app.router.add_post("/api/calendar", api_calendar)
    app.router.add_post("/api/todo", api_todo)
    app.router.add_get("/api/github/sites", api_github_sites)
    app.router.add_post("/api/releases/refresh", api_releases_refresh)
    app.router.add_get("/api/poster/{sid}", api_poster)
    app.router.add_post("/api/focus", api_focus)
    app.router.add_post("/api/update/{action}", api_update)
    app.router.add_post("/api/pad/driver", api_pad_driver)
    app.router.add_get("/trakt", trakt_page)
    app.router.add_post("/trakt/setup", trakt_setup)
    app.router.add_post("/api/power/{name}", api_power)
    app.router.add_get("/api/settings", api_settings_get)
    app.router.add_post("/api/settings", api_settings_save)
    app.router.add_get("/api/geocode", api_geocode)
    app.router.add_get("/api/peek", api_peek)
    app.router.add_route("*", "/api/alerts", api_alerts)
    app.router.add_post("/api/notif/clear", api_notif_clear)
    app.router.add_route("*", "/api/wifi-check", api_wifi_check)
    app.router.add_post("/api/github/refresh", api_github_refresh)
    app.router.add_get("/github", github_page)
    app.router.add_post("/github/setup", github_setup)
    app.router.add_get("/api/processes", api_processes)
    app.router.add_post("/api/process/end", api_process_end)
    app.router.add_get("/spotify", spotify_page)
    app.router.add_post("/spotify/setup", spotify_setup)
    app.router.add_get("/spotify/login", spotify_login)
    app.router.add_get("/spotify/callback", spotify_callback)
    app.on_startup.append(start_background)
    app.on_cleanup.append(stop_background)

    say("=" * 60)
    say(" The DeskBoard is running")
    say(f" USB link (type on phone):   http://localhost:{PORT}/?key={KEY}")
    if HOST != "127.0.0.1":
        say(f" Wi-Fi link (same network):  http://{lan_ip()}:{PORT}/?key={KEY}")
    say(f" Media controls: {'on' if HAVE_MEDIA else 'off (winrt not installed)'}")
    say(f" Notifications:  {'checking...' if HAVE_NOTIF else 'off (winrt not installed)'}")
    say(" Temps need LibreHardwareMonitor running with its web server on.")
    say(" Press Ctrl+C to stop.")
    say("=" * 60)
    log(f"server starting on port {PORT}  (media={'on' if HAVE_MEDIA else 'off'}, "
        f"notifications={'on' if HAVE_NOTIF else 'off'})")
    socks = []
    main_sock = _listen_socket()
    main_sock.bind((HOST, PORT))
    socks.append(main_sock)
    try:
        lan_sock = _listen_socket()
        lan_sock.bind(("0.0.0.0", LAN_TOUCHPAD_PORT))
        socks.append(lan_sock)
        log(f"[wifi-link] direct Wi-Fi link listening on port {LAN_TOUCHPAD_PORT} (phone only)")
    except OSError as exc:
        log(f"[wifi-link] direct Wi-Fi link unavailable ({exc}) - using the ADB link")
    ts_ip = tailscale_ip()
    if ts_ip:
        try:
            remote_sock = _listen_socket()
            remote_sock.bind((ts_ip, REMOTE_PORT))  # bound to the Tailscale address only - home Wi-Fi/internet can't reach it
            socks.append(remote_sock)
            REMOTE["ip"] = ts_ip
            log(f"[remote] Remote mode on http://{ts_ip}:{REMOTE_PORT} (your Tailscale devices only)")
        except OSError as exc:
            log(f"[remote] couldn't start Remote mode ({exc})")
    else:
        log("[remote] Tailscale not running - Remote mode off")
    start_tray()
    web.run_app(app, sock=socks, print=None)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log("CRASH: " + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
        raise
