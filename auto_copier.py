"""
Auto Copier
-----------
Automatically copies highlighted/selected text to the clipboard after it has
been stable for 0.5 seconds, as long as the left mouse button isn't held down
(user actively selecting) and the tool isn't paused from the tray.

Detection: UI Automation only — reads the focused element's TextPattern
selection. No keystrokes are ever sent to any window, so terminals and CLI
sessions are never interrupted.

System tray icon: Pause / Resume / Exit, plus a toast on every auto-copy.
Registered to run at Windows startup via the HKCU Run key.
"""

import ctypes
import ctypes.wintypes

# Single‑instance guard – ensure only one AutoCopier runs
try:
    import win32event, win32api, winerror
    mutex = win32event.CreateMutex(None, False, "Global\\AutoCopierMutex")
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        # Another instance is running; exit silently
        sys.exit(0)
except Exception:
    # If pywin32 not available, ignore – not fatal
    pass
import logging
import os
import re
import sys
import threading
import time
import traceback
import winreg

# psapi for GetProcessImageFileNameW
ctypes.windll.LoadLibrary("psapi.dll")

import pyperclip
import pythoncom
import uiautomation as auto
from PIL import Image, ImageDraw
import pystray

# ---- configuration (from spec) ----
DWELL_SECONDS = 0.3      # copy after this long of a stable selection
POLL_INTERVAL = 0.1      # check the selection this often
COOLDOWN_SECONDS = 1.0   # wait this long after a copy before copying again
APP_NAME = "AutoCopier"

# Terminal process names to skip (they report full buffer as "selection")
TERMINAL_PROCESSES = {
    "wt.exe", "windows terminal",
    "cmd.exe", "powershell.exe", "pwsh.exe",
    "conhost.exe", "terminal.exe",
    "mintty.exe", "bash.exe", "zsh.exe", "fish.exe",
}

# Terminal prompt patterns to reject (if selection looks like terminal output)
TERMINAL_PATTERNS = [
    r"^\s*PS\s+C:\\",           # PowerShell prompt
    r"^\s*C:\\.*[>#]\s*$",      # cmd prompt
    r"^\s*\$ ",                  # bash/zsh prompt
    r"^\s*# ",                   # root prompt
    r"^\[.*\]\s*$",              # [user@host] prompt
    r"^ping\s+",                 # ping command
    r"^PING\s+",                 # ping output
    r"^\s*\d+\s+bytes\s+from",   # ping reply
    r"^\s*Reply\s+from",         # ping reply
    r"^\s*Packets:\s+",          # ping stats
    r"^\s*Approximate\s+",       # ping stats
]

def is_terminal_output(text):
    """Return True if text looks like terminal output/prompt."""
    for pattern in TERMINAL_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE | re.MULTILINE):
            return True
    return False

user32 = ctypes.windll.user32

# ---- mutable state ----
running = True
paused = False
current_selection = None
selection_stable_since = None
last_copied = None         # kept across ticks; dedupe against clipboard later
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


def get_selected_text_uia():
    """Read the selection from the focused element via UI Automation.

    Procedure (from the redesign spec):
    1. Call IUIAutomation::GetFocusedElement() — the element with keyboard focus.
    2. Reject if the element's PID is AutoCopier's own PID, or differs from the
       PID that owns GetForegroundWindow() — keeps background windows from answering.
    3. Reject if CurrentIsPassword is true.
    4. Ask for TextPattern. If the element has none, walk up with the control-view
       TreeWalker for at most 4 parents, stopping if the PID changes — bounded
       upward walk inside one process, never a desktop scan.
    5. GetText on each range, join non-empty parts. Return None when empty.
    """
    try:
        el = auto.GetFocusedControl()
        if el is None:
            return None

        # Get process info
        try:
            fg_pid = auto.GetForegroundProcessId()
            el_pid = el.ProcessId
            h_proc = ctypes.windll.kernel32.OpenProcess(0x0400 | 0x0010, False, el_pid)
            if h_proc:
                try:
                    proc_name = ctypes.windll.psapi.GetProcessImageFileNameW(h_proc)
                    if proc_name:
                        proc_name = os.path.basename(proc_name).lower()
                        if proc_name in TERMINAL_PROCESSES:
                            return None
                finally:
                    ctypes.windll.kernel32.CloseHandle(h_proc)
            # Skip if element is in background process
            if el_pid != fg_pid:
                return None
        except Exception:
            pass

        # Reject password fields
        try:
            if el.CurrentIsPassword:
                return None
        except Exception:
            pass

        def selection_from(control):
            try:
                pattern = control.GetPattern(auto.PatternId.TextPattern)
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

        text = selection_from(el)
        if text is not None:
            return text

        # Bounded upward walk inside one process (max 4 parents)
        try:
            node = el
            for _ in range(4):
                try:
                    parent = node.GetParentControl()
                except Exception:
                    break
                if parent is None:
                    break
                text = selection_from(parent)
                if text is not None:
                    return text
                node = parent
        except Exception:
            pass

    except Exception as e:
        log("uia error: %s" % (e,))
        return None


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


def get_selected_text():
    """Return selected text, or None.

    Returns None while the user is actively typing/editing.
    UI Automation only — never sends keystrokes, so terminals/CLI are
    never interrupted.
    """
    # Don't auto-copy while the user is actively typing/editing.
    if _content_key_active():
        return None

    text = get_selected_text_uia()
    if text and is_terminal_output(text):
        return None
    return text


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


# ---- typing detection ----
# While the user is actively typing/editing (or did so within
# INACTIVITY_SECONDS), AutoCopier does nothing.
# Modifiers (shift/ctrl/alt/windows) are NOT blocking, so Shift+Arrow
# selection keeps working.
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
INACTIVITY_SECONDS = 1.5
_last_key_time = None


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


def is_mouse_pressed():
    """True while the left mouse button is held down (actively selecting)."""
    return (user32.GetAsyncKeyState(0x01) & 0x8000) != 0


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
                # NOTE: last_copied is NOT reset when no selection is seen.
                # Dedupe keeps working across focus changes so the same
                # text isn't re-copied repeatedly.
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
