"""
Auto Copier
-----------
Automatically copies highlighted/selected text to the clipboard after it has
been stable for 1.1 seconds, as long as the left mouse button isn't held down
(user actively selecting) and the tool isn't paused from the tray.

Detection order:
  1. UI Automation (works in browsers, Office, editors that expose text)
  2. Synthetic Ctrl+C + read clipboard (fallback for almost any app — throttled,
     never used in console/terminal windows)

System tray icon: Pause / Resume / Exit, plus a toast on every auto-copy.
Registered to run at Windows startup via the HKCU Run key.
"""

import ctypes
import ctypes.wintypes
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
CTRLC_THROTTLE = 2.0     # min seconds between Ctrl+C fallback attempts on one window
APP_NAME = "AutoCopier"

# pyautogui fail-safe would trip on accidental corner moves; disable for bg use
pyautogui.FAILSAFE = False

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# ---- mutable state ----
running = True
paused = False
current_selection = None
selection_stable_since = None
last_copied = None
last_copy_time = 0.0

# Ctrl+C fallback throttling state
last_ctrlc_window = None
last_ctrlc_time = 0.0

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


def get_foreground_window_class():
    """Return the window class name of the foreground window (e.g. 'ConsoleWindowClass')."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def is_console_window():
    """True when the foreground window is a classic console (cmd, PowerShell, etc.).

    We never send Ctrl+C into these — UIA can't read terminal selection anyway,
    and spamming Ctrl+C would interrupt running programs and wreck the clipboard.
    """
    return get_foreground_window_class() == "ConsoleWindowClass"


def should_try_ctrlc(hwnd):
    """Throttle the Ctrl+C fallback: at most once per CTRLC_THROTTLE seconds per window."""
    global last_ctrlc_window, last_ctrlc_time
    now = time.time()
    if hwnd == last_ctrlc_window and now - last_ctrlc_time < CTRLC_THROTTLE:
        return False
    last_ctrlc_window = hwnd
    last_ctrlc_time = now
    return True


def is_mouse_pressed():
    """True while the left mouse button is held down (actively selecting)."""
    return (user32.GetAsyncKeyState(0x01) & 0x8000) != 0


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
    """Return selected text, or None. Never spams Ctrl+C."""
    text = get_selected_text_uia()
    if text is not None:
        return text
    # UIA couldn't read anything. Only then consider the Ctrl+C fallback,
    # throttled and never inside a console window.
    if is_console_window():
        return None
    hwnd = user32.GetForegroundWindow()
    if not should_try_ctrlc(hwnd):
        return None
    return get_selected_text_ctrlc()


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
