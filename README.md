# Auto Copier

Automatically copies highlighted/selected text to the clipboard after it has been stable for **1.1 seconds** — no hotkey needed. Built for Windows 11, bundled as a single `.exe`.

## How it works

- Polls the current selection every **100 ms** (UI Automation first, `Ctrl+C` fallback).
- Starts a **1.1 s** dwell timer once text is highlighted.
- The timer **resets whenever the selection changes**, so mid-drag / mid-highlight text is never copied.
- Also skips copying while the **left mouse button is held down** (you're actively selecting).
- After copying, a **1 second cooldown** prevents re-copying the same selection.
- Copies text exactly as selected (no cleanup).

## Tray icon

Runs in the system tray with:

- **Pause / Resume** — temporarily stop auto-copying.
- **Exit** — quit the tool.

A small toast ("Copied: ...") appears each time it auto-copies.

## Startup

On first run it registers itself under `HKCU\...\Run` so it launches with Windows.

## Files

| File | Purpose |
|------|---------|
| `auto_copier.py` | Python source |
| `AutoCopier.spec` | PyInstaller spec |
| `dist/AutoCopier.exe` | Bundled standalone executable (built with PyInstaller) |

## Build

```bash
pip install uiautomation pyperclip pystray pyautogui pynput pyinstaller pillow pywin32
python -m PyInstaller --onefile --noconsole --name AutoCopier auto_copier.py
```

Output lands in `dist/AutoCopier.exe`.

## Privacy

Everything runs locally. Selected text never leaves your machine — it only touches your clipboard.
