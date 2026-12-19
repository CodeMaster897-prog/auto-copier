# Auto Copier

Automatically copies highlighted/selected text to the clipboard after it has been stable for **0.5 seconds** — no hotkey required. Windows 11, single standalone `.exe`.

> **v3 (current build): no keystrokes are ever sent.** The tool never presses `Ctrl+C`, `Ctrl+V`, or any other key. It only reads selected text through Windows UI Automation and writes the result to your clipboard.

## What it does

- Polls for a selection in supported apps every 100 ms.
- After **0.5 s** of a stable selection, copies that text to the clipboard.
- The timer restarts whenever the selection changes, so text you're still dragging/highlighting is never auto-copied.
- Skips firing while the left mouse button is held (actively selecting).
- Waits **1 s** after a copy before copying again (prevents re-copying).
- Copies text exactly as selected — no trimming or cleanup.
- Shows a tray toast ("Copied: ...") when it fires.

## What it never does

- Send keystrokes to any window (no `Ctrl+C`, no `Ctrl+V`, no synthetic input). This is why it cannot close or interrupt terminals/CLI sessions.
- Access your screen, network, or any account. No telemetry.

## Where it works (auto-copy)

Detection is via **UI Automation** (Windows' accessibility API), which must expose the selected text. Works in many apps, e.g.:

- Browsers (Chrome/Edge/Firefox, for selections the page/editor exposes)
- Microsoft Office (Word, Excel, etc.)
- Notepad and many Windows editors
- Most standard desktop apps with text controls

## Where it does not (by design)

- **Terminals and CLI tools** — cmd, PowerShell, Windows Terminal, VS Code integrated terminal, Claude Code CLI, etc. Their selection isn't exposed to UI Automation, and the tool sends no keystrokes, so it leaves them untouched. You can still select and copy/paste manually. (See "Terminal / CLI support" below.)

## Tray icon

- **Pause / Resume** — toggle auto-copy on/off.
- **Exit** — quit.

A small toast appears on each auto-copy.

## Startup

On launch it registers itself in `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` under "AutoCopier" so it starts with Windows. The registered path is whichever executable launched it — launching the desktop `AutoCopier.exe` updates it to that path.

## Use

1. If an older AutoCopier is running, exit it (tray → Exit) so only one instance runs.
2. Double-click `AutoCopier.exe` (desktop copy or `dist/AutoCopier.exe`).
3. In a supported app, select text; after ~0.5 s it copies to the clipboard; paste with Ctrl+V.
4. In a terminal/CLI, copy/paste manually.

Troubleshooting:

- Nothing happens in an app: check `%APPDATA%\AutoCopier\autocopier.log` for `uia error` entries — the app may not expose text via UIA.
- Auto-copy firing when unwanted: tray → Pause, or Exit.
- Two tray icons / old behavior: exit all AutoCopier processes and launch the new exe.

## Files

| File | Purpose |
|------|---------|
| `auto_copier.py` | Python source (UI Automation only, no keystrokes) |
| `dist/AutoCopier.exe` | Built standalone executable (committed) |
| `AutoCopier.spec` | PyInstaller spec |
| `README.md` | This file |

## Build from source

```bash
pip install uiautomation pyperclip pystray pillow pywin32 pyinstaller
python -m PyInstaller --onefile --noconsole --name AutoCopier auto_copier.py
```

Output: `dist/AutoCopier.exe`.

## Privacy

All processing is local. Selected text is read on-device and written only to your clipboard. No network calls, no telemetry, nothing leaves the machine.

## Terminal / CLI support (roadmap)

Terminals/CLIs (including Claude Code CLI) currently do not auto-copy: their selection isn't exposed to UI Automation, and the tool intentionally sends no keystrokes so sessions can't be interrupted. Options under evaluation, to be validated per terminal host:

1. Use the terminal's own copy-on-select (if supported) — no keystrokes from AutoCopier.
2. Use the terminal host's non-interrupting copy command (e.g. Windows Terminal's copy shortcut, conhost's Ctrl+Insert) — but this requires keystrokes and a way to know when the selection is stable; terminals don't expose selection to AutoCopier, so this would be heuristic/opt-in per app.
3. Integrate with the CLI itself (not universal).

No `Ctrl+C`/SIGINT-style keys will be used, since those can interrupt or close processes.

## Changelog

- **v3.1:** 0.5s dwell; terminal process name + output pattern filtering; persistent dedupe across focus changes; UIA-only read path with bounded parent walk.
- **v3:** removed all Ctrl+C/keystroke injection; UI Automation only; terminals/CLI untouched; README expanded; built exe included.
