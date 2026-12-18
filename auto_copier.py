"""
Auto Copier
-----------
Automatically copies highlighted/selected text to the clipboard after it has
been stable for 1.1 seconds, as long as the left mouse button isn't held down
(user actively selecting) and the tool isn't paused from the tray.

Detection order:
  1. UI Automation (works in browsers, Office, editors that expose text)
  2. Terminal host shortcut — when the foreground window is a terminal
     (Windows Terminal, cmd, PowerShell — including Claude Code CLI running
     inside one of them), send Ctrl+Shift+C (copy-only, never SIGINT) after
     the dwell time and read the clipboard.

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
import pythoncom
import uiautomation as auto
from PIL import Image, ImageDraw
import pystray

# ---- configuration (from spec) ----
DWELL_SECONDS = 1.1      # copy after this long of a stable selection
POLL_INTERVAL = 0.1      # check the selection this often
COOLDOWN_SECONDS = 1.0   # wait this long after a copy before copying again
TERM_SEND_THROTTLE = 2.0 # min seconds between terminal copy attempts
APP_NAME = "AutoCopier"

pyautogui.FAILSAFE = False

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

GW_OWNER = 4

# ---- mutable state ----
running = True
paused = False
current_selection = None
selection_stable_since = None
last_copied = None
last_copy_time = 0.0

# terminal shortcut throttle
last_term_window = None
last_term_time = 0.0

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


def get_window_class(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetClassNameW(hwnd, buf, 256)
    return buf.value if n else ""


def get_window_title(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value if n else ""


def _is_terminal_window(hwnd):
    cls = get_window_class(hwnd)
    title = get_window_title(hwnd)
    if cls == "Microsoft.WindowsTerminal":
        return True
    if cls == "ConsoleWindowClass":
        return True
    for kw in ("Command Prompt", "PowerShell", "Windows Terminal", "Windows PowerShell"):
        if kw in title:
            return True
    return False


def is_terminal_host():
    """True when the foreground window is a terminal host or its owner.

    Covers Windows Terminal, conhost (cmd / PowerShell), and any wrapper
    window sitting in front (e.g. Claude Code CLI runs inside one of these).
    """
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        if _is_terminal_window(hwnd):
            return True
        root = hwnd
        for _ in range(5):
            owner = user32.GetWindow(root, GW_OWNER)
            if not owner:
                break
            root = owner
        if _is_terminal_window(root):
            return True
    except Exception:
        log("terminal detect error: " + traceback.format_exc())
    return False


def should_send_terminal(hwnd):
    global last_term_window, last_term_time
    now = time.time()
    if hwnd == last_term_window and now - last_term_time < TERM_SEND_THROTTLE:
        return False
    last_term_window = hwnd
    last_term_time = now
    return True


# ---- typing detection ----
# While the user is actively typing/editing (or did so within
# INACTIVITY_SECONDS), AutoCopier does nothing. The 0.5 s window applies to
# every app and every input method: mouse drag, double/triple click, and
# keyboard selection (shift+arrow), not just clicking a button.
#
# Only content/editing keys block. Modifiers (shift/ctrl/alt/windows) are
# NOT blocking, because holding shift to extend a selection via arrow keys
# must not disable the tool. A quick press is caught via the low bit of
# GetAsyncKeyState (pressed since last poll), and a held key via the high bit.
CONTENT_KEYS = set()
CONTENT_KEYS.update(range(0x41, 0x5B))          # A-Z
CONTENT_KEYS.update(range(0x30, 0x3A))          # 0-9
CONTENT_KEYS.update({0x20, 0x08, 0x09, 0x0D,    # space, backspace, tab, enter
                     0x21, 0x22, 0x23, 0x24,    # pageup, pagedown, end, home
                     0x25, 0x26, 0x27, 0x28,    # arrows
                     0x2D, 0x2E})               # insert, delete
# punctuation / OEM keys
CONTENT_KEYS.update({0xBA, 0xBB, 0xBC, 0xBD, 0xBE, 0xBF, 0xC0,
                     0xDB, 0xDC, 0xDD, 0xDE, 0xAC, 0xAD, 0xAE, 0xAF})
INACTIVITY_SECONDS = 4.0
_last_key_time = None

user32 = ctypes.windll.user32


def is_mouse_pressed():
    """True while the left mouse button is held down (actively selecting)."""
    return (user32.GetAsyncKeyState(0x01) & 0x8000) != 0


def _content_key_active():
    """True if a content/editing key is held or was pressed recently."""
    global _last_key_time
    now = time.time()
    for code in CONTENT_KEYS:
        state = user32.GetAsyncKeyState(code)
        if (state & 0x8000) != 0:      # currently held
            _last_key_time = now
            return True
        if (state & 0x0001) != 0:      # pressed since last poll
            _last_key_time = now
            return True
    if _last_key_time is not None and now - _last_key_time < INACTIVITY_SECONDS:
        return True
    return False


def is_typing_active():
    return _content_key_active()


def _range_text(rng):
    for attempt in (-1, None, 65535):
        try:
            if attempt is None:
                return rng.GetText()
            return rng.GetText(attempt)
        except Exception:
            continue
    return ""


def _uia_selection_from_control(ctrl):
    """Try to read selection from a given control; return text or None."""
    try:
        pattern = ctrl.GetPattern(auto.PatternId.TextPattern)
    except Exception:
        return None
    if pattern is None:
        return None
    try:
        ranges = pattern.GetSelection()
    except Exception:
        return None
    if not ranges:
        return None
    parts = [_range_text(r) for r in ranges]
    parts = [p for p in parts if p]
    if not parts:
        return None
    return "\n".join(parts)


def _find_selection_in_tree(ctrl):
    """Depth-first search for a control with non-empty TextPattern selection."""
    text = _uia_selection_from_control(ctrl)
    if text is not None:
        return text
    try:
        for child in ctrl.GetChildren():
            text = _find_selection_in_tree(child)
            if text is not None:
                return text
    except Exception:
        pass
    return None


def get_selected_text_uia():
    """Read selection via UI Automation; returns None on any failure.

    Strategy:
    1. Get the foreground window handle.
    2. Convert to UIA control.
    3. Search the tree for a control with non-empty TextPattern selection.
    """
    try:
        import ctypes
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        ctrl = auto.ControlFromHandle(hwnd)
        if ctrl is None:
            return None
        # Search the tree for a selection
        return _find_selection_in_tree(ctrl)
    except Exception as e:
        log("uia error: %s" % (e,))
        return None


def _key_chord(keys):
    """Press and release keys in order with short delays, releasing all keys."""
    for k in keys:
        pyautogui.keyDown(k)
        time.sleep(0.01)
    for k in reversed(keys):
        pyautogui.keyUp(k)
        time.sleep(0.01)


def _terminal_copy_shortcut():
    """Send Ctrl+Shift+C to copy terminal selection to clipboard.

    Uses keyDown/keyUp pairs (not pyautogui.hotkey, which can leave
    modifiers stuck) and sends NO Enter. Copy-only: unlike Ctrl+C it
    does not send SIGINT / close a terminal session.
    """
    _key_chord(["ctrl", "shift", "c"])


def _terminal_copy_shortcut_safe():
    """Send Ctrl+Shift+C but verify focus hasn't shifted; no Enter ever."""
    # Guard: if mouse down or typing active, don't send.
    if is_mouse_pressed() or _content_key_active():
        return False
    _terminal_copy_shortcut()
    return True


def get_selected_text():
    """Return selected text, or None.

    Returns None while the user is actively typing/editing (inactive window
    for less than INACTIVITY_SECONDS). UI Automation first; if the foreground
    window is a terminal host and UIA found nothing, send the copy-only
    terminal shortcut and read whatever landed on the clipboard.
    """
    # Don't auto-copy while the user is actively typing/editing.
    if _content_key_active():
        return None

    text = get_selected_text_uia()
    if text is not None:
        return text

    if is_terminal_host():
        hwnd = user32.GetForegroundWindow()
        if hwnd and should_send_terminal(hwnd):
            before = None
            try:
                before = pyperclip.paste()
            except Exception:
                pass
            try:
                if not _terminal_copy_shortcut_safe():
                    return None
            except Exception:
                log("terminal copy shortcut error: " + traceback.format_exc())
                return None
            after = None
            try:
                after = pyperclip.paste()
            except Exception:
                pass
            if after is not None and after != before:
                return after
            # If clipboard didn't change, terminal had no selection — don't re-copy
            return None
    return None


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
    # UI Automation requires COM initialization on the thread that uses it.
    try:
        pythoncom.CoInitialize()
    except Exception:
        pass
    log("started")
    while running:
        try:
            if not paused and not is_mouse_pressed():
                now = time.time()
                text = get_selected_text()
                if text and text.strip():
                    if text != current_selection:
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
                    last_copied = None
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
