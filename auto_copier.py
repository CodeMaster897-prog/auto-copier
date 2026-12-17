"""
Auto Copier
-----------
Automatically copies highlighted/selected text to the clipboard after it has
been stable for 1.1 seconds, as long as the left mouse button isn't held down
(user actively selecting) and the tool isn't paused from the tray.

Detection order:
  1. UI Automation (works in browsers, Office, editors that expose text)
  2. Synthetic Ctrl+C + read clipboard (fallback for almost any app)

System tray icon: Pause / Resume / Exit, plus a toast on every auto-copy.
Registered to run at Windows startup via the HKCU Run key.
"""

import ctypes
import logging
import os
import sys
import threading
import time
import traceback
import winreg

import pyautogui
import pyperclip
import uiautomation as auto
from PIL import Image, ImageDraw
import pystray

# ---- configuration (from spec) ----
DWELL_SECONDS = 1.1      # copy after this long of a stable selection
POLL_INTERVAL = 0.1      # check the selection this often
COOLDOWN_SECONDS = 1.0   # wait this long after a copy before copying again
APP_NAME = "AutoCopier"

# pyautogui fail-safe would trip on accidental corner moves; disable for bg use
pyautogui.FAILSAFE = False

# ---- mutable state ----
running = True
paused = False
current_selection = None
selection_stable_since = None
last_copied = None
last_copy_time = 0.0

# ---- logging ----
log_dir = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME)
os.makedirs(log_dir, exist_ok=True)
logging.basicConfig(
    filename=os.path.join(log_dir, "autocopier.log"),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)


def log(msg):
    logging.info(msg)


def is_mouse_pressed():
    """True while the left mouse button is held down (actively selecting)."""
    return (ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000) != 0


def _range_text(rng):
    """Best-effort read of text from a UIA TextRange."""
    for attempt in (-1, None, 65535):
        try:
            if attempt is None:
                return rng.GetText()
            return rng.GetText(attempt)
        except Exception:
            continue
    return ""


def get_selected_text_uia():
    """Read the current selection via UI Automation."""
    try:
        ctrl = auto.GetFocusedControl()
        if ctrl is None:
            return None
        try:
            pattern = ctrl.GetPattern(auto.PatternId.TextPattern)
        except Exception:
            pattern = None
        if pattern is None:
            return None
        try:
            ranges = pattern.GetSelection()
        except Exception:
            ranges = None
        if not ranges:
            return None
        parts = [_range_text(r) for r in ranges]
        parts = [p for p in parts if p]
        if not parts:
            return None
        return "\n".join(parts)
    except Exception:
        log("uia error: " + traceback.format_exc())
        return None


def get_selected_text_ctrlc():
    """Fallback: send Ctrl+C and read what landed on the clipboard."""
    before = None
    try:
        before = pyperclip.paste()
    except Exception:
        pass
    try:
        pyautogui.hotkey("ctrl", "c")
        time.sleep(0.06)
    except Exception:
        log("ctrl+c error: " + traceback.format_exc())
        return None
    after = None
    try:
        after = pyperclip.paste()
    except Exception:
        pass
    if after is not None and after != before:
        return after
    return None


def get_selected_text():
    return get_selected_text_uia() or get_selected_text_ctrlc()


def copy_to_clipboard(text):
    try:
        pyperclip.copy(text)
    except Exception:
        log("clipboard write error: " + traceback.format_exc())


def make_icon_image():
    size = 64
    img = Image.new("RGB", (size, size), (30, 136, 229))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([6, 6, size - 6, size - 6], radius=18, fill=(255, 255, 255))
    d.arc([19, 19, size - 19, size - 19], start=170, end=370,
          fill=(30, 136, 229), width=9)
    return img


def tray_exit(icon, item):
    global running
    running = False
    try:
        icon.stop()
    except Exception:
        pass


def toggle_pause(icon, item):
    global paused
    paused = not paused
    try:
        icon.notify(APP_NAME, "Paused" if paused else "Resumed")
    except Exception:
        pass


def build_menu():
    return pystray.Menu(
        pystray.MenuItem("Pause / Resume", toggle_pause),
        pystray.MenuItem("Exit", tray_exit),
    )


def enable_startup():
    """Add a HKCU Run value so AutoCopier starts with Windows."""
    try:
        target = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run",
                             0, winreg.KEY_SET_VALUE)
        winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, target)
        winreg.CloseKey(key)
        log("startup enabled: " + target)
    except Exception:
        log("startup error: " + traceback.format_exc())


def main_loop(icon):
    global running, current_selection, selection_stable_since, last_copied, last_copy_time
    log("started")
    while running:
        try:
            if not paused and not is_mouse_pressed():
                now = time.time()
                text = get_selected_text()
                if text and text.strip():
                    if text != current_selection:
                        # selection changed -> restart dwell timer
                        current_selection = text
                        selection_stable_since = now
                    elif (selection_stable_since is not None
                          and now - selection_stable_since >= DWELL_SECONDS
                          and now >= last_copy_time + COOLDOWN_SECONDS
                          and text != last_copied):
                        copy_to_clipboard(text)
                        last_copied = text
                        last_copy_time = now
                        selection_stable_since = None
                        log("copied: " + repr(text[:80]))
                        try:
                            icon.notify(APP_NAME, "Copied: " + text[:80])
                        except Exception:
                            pass
                else:
                    current_selection = None
                    selection_stable_since = None
                    last_copied = None  # allow re-copy on next selection
            time.sleep(POLL_INTERVAL)
        except Exception:
            log("loop error: " + traceback.format_exc())
            time.sleep(POLL_INTERVAL)


def main():
    icon = pystray.Icon(APP_NAME, make_icon_image(), APP_NAME, menu=build_menu())
    enable_startup()
    threading.Thread(target=main_loop, args=(icon,), daemon=True).start()
    icon.run()


if __name__ == "__main__":
    main()
