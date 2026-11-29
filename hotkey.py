"""Vaani hotkeys for Windows: hold the keys, speak, let go.

  Ctrl+Alt        English: the clean English is pasted into the window you are typing in
                  (and left on the clipboard).
  Ctrl+Shift+Alt  udhaar: the sentence is saved in the udhaar book (udhaar.json), with a
                  "Saved: name, amount" note.
Hold only those keys. Recording starts after 0.4 seconds, so normal shortcuts that use them
(Ctrl+Alt+Del, Ctrl+Shift+T, AltGr+4 for the rupee sign) never start a recording. Pressing any
other key while recording cancels it. The real keys in use are printed at start.

Run:  python hotkey.py          (keep the window open; Ctrl+C to stop)
      python hotkey.py --test   (record 3 seconds, print the transcript and English, no paste)
Options: --text-key "ctrl+alt"  --udhaar-key "ctrl+shift+alt"  (or a key like "ctrl+alt+e", "f9")
         --log-keys  (print every key press and release in this window, to find a key problem)

Uses the same pipeline as transcribe.py and udhaar.py; only the recording and the
paste are new here. Windows only. Not part of the Docker web app.
"""
import argparse
import ctypes
import io
import os
import queue
import signal
import tempfile
import sys
import threading
import time
import traceback
import tkinter as tk
import wave
import winsound
from ctypes import wintypes

import numpy as np
import sounddevice as sd

import overlay
import transcribe as vaani
import udhaar

MAX_SECONDS = 30  # same limit as the web page (Sarvam's quick API takes clips under 30 seconds)
MIN_SECONDS = 1.0  # shorter than this is treated as a tap, not speech
POLL_MS = 30

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

# Low-level keyboard hook: sees Ctrl/Alt/Shift being held (and prints keys for --log-keys).
HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


KEY_NAMES = {0x08: "backspace", 0x09: "tab", 0x0D: "enter", 0x10: "shift", 0x11: "ctrl", 0x12: "alt",
             0x14: "caps lock", 0x1B: "esc", 0x20: "space", 0x5B: "left win", 0x5C: "right win",
             0xA0: "left shift", 0xA1: "right shift", 0xA2: "left ctrl", 0xA3: "right ctrl",
             0xA4: "left alt", 0xA5: "right alt (AltGr)"}


def key_name(vk):
    if vk in KEY_NAMES:
        return KEY_NAMES[vk]
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk).lower()
    if 0x70 <= vk <= 0x7B:
        return f"f{vk - 0x6F}"
    return f"key 0x{vk:02X}"


WM_HOTKEY = 0x0312
MODIFIERS = {"ctrl": (0x0002, 0x11), "alt": (0x0001, 0x12), "shift": (0x0004, 0x10), "win": (0x0008, 0x5B)}
MOD_NOREPEAT = 0x4000
VK_V = 0x56
KEYEVENTF_KEYUP = 0x0002


HOLD_DELAY = 0.4  # seconds the keys must be held, alone, before recording starts
SWITCH_SECONDS = 1.5  # Shift added to Ctrl+Alt within this time switches English to udhaar


def parse_hotkey(text):
    # "ctrl+alt+space" -> (RegisterHotKey modifier flags, the main key's code, the modifier key codes)
    # "ctrl+alt"       -> (0, None, the modifier key codes): held on their own, no main key
    parts = [part.strip().lower() for part in text.split("+")]
    if len(parts) >= 2 and all(part in MODIFIERS and part != "win" for part in parts):
        if len(set(parts)) != len(parts):
            raise ValueError(f"'{text}': each key once, e.g. ctrl+alt")
        return 0, None, [MODIFIERS[part][1] for part in parts]
    *mods, key = parts
    is_function_key = key.startswith("f") and key[1:].isdigit()
    if (not mods and not is_function_key) or any(mod not in MODIFIERS for mod in mods):
        raise ValueError(f"'{text}': hold two or three of ctrl, alt, shift (e.g. ctrl+alt), or use "
                         "ctrl, alt, shift or win and one key (e.g. ctrl+alt+e), or an F key (e.g. f9)")
    if key == "space":
        vk = 0x20
    elif len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    elif key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 12:
        vk = 0x70 + int(key[1:]) - 1
    else:
        raise ValueError(f"'{text}': the last key must be a letter, a digit, space or F1-F12")
    flags = 0
    for mod in mods:
        flags |= MODIFIERS[mod][0]
    return flags, vk, [MODIFIERS[mod][1] for mod in mods]


def pretty_key(text):
    # "ctrl+alt+e" -> "Ctrl+Alt+E", as written on the keyboard
    return "+".join(part.strip().upper() if len(part.strip()) <= 3 and part.strip().startswith("f")
                    or len(part.strip()) == 1 else part.strip().title() for part in text.split("+"))


def is_down(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


class HeldKeys:
    """Which of Ctrl, Alt, Shift and Win are held right now, and whether any other key was
    pressed while they were. Filled in by the keyboard hook; read by the main loop."""
    NAMES = {0x10: "shift", 0xA0: "shift", 0xA1: "shift", 0x11: "ctrl", 0xA2: "ctrl", 0xA3: "ctrl",
             0x12: "alt", 0xA4: "alt", 0xA5: "alt", 0x5B: "win", 0x5C: "win"}
    CODES = {"shift": (0x10,), "ctrl": (0x11,), "alt": (0x12,), "win": (0x5B, 0x5C)}

    def __init__(self):
        self.lock = threading.Lock()
        self.held = set()
        self.down_at = {}      # when each held key was pressed
        self.combo, self.since = frozenset(), 0.0
        self.spoiled = False   # another key was pressed: this is a shortcut, not speech
        self.used = False      # a recording started since the keys were last all let go
        self.last_other = 0.0  # when a non-modifier key was last pressed

    def key(self, vk, down):
        with self.lock:
            name = self.NAMES.get(vk)
            now = time.time()
            if name:
                if down:
                    if name not in self.held:
                        self.down_at[name] = now
                    self.held.add(name)
                else:
                    self.held.discard(name)
            elif down:
                self.spoiled, self.last_other = True, now
            self._update(now)

    def _update(self, now):
        combo = frozenset(self.held)
        if combo != self.combo:
            self.combo, self.since = combo, now
        if not self.held:
            # Everything let go: the next hold is a fresh start. (Letting go one key at a time
            # after speaking must not start a second recording.)
            self.spoiled = self.used = False

    def forget_released(self):
        # Windows can lose a key-up while the lock screen, Ctrl+Alt+Del or an admin prompt is
        # in front. A key "held" here but not really down would block the hotkeys, so drop it.
        # (The hook sees a key a moment before Windows marks it down, so new keys are skipped.)
        with self.lock:
            now = time.time()
            gone = {name for name in self.held if now - self.down_at.get(name, 0) > 0.5
                    and not any(is_down(code) for code in self.CODES[name])}
            if gone:
                self.held -= gone
                self._update(now)

    def ready(self, wanted):
        # True once, when exactly `wanted` has been held alone for HOLD_DELAY seconds.
        with self.lock:
            if (self.combo == wanted and not self.spoiled and not self.used
                    and time.time() - self.since >= HOLD_DELAY):
                self.used = True
                return True
            return False


def listen_for_hotkeys(hotkeys, events, held_keys, log_keys=False):
    # Runs in its own thread: Windows sends hotkey presses to the thread that registered them.
    # Registered hotkeys (a key like ctrl+alt+e) are swallowed, so they don't also type into
    # your window. Held keys (ctrl+alt) are only watched, never swallowed.
    for hotkey_id, (_, (flags, vk, _)) in hotkeys.items():
        if vk is None or user32.RegisterHotKey(None, hotkey_id, flags | MOD_NOREPEAT, vk):
            events.put(("registered", hotkey_id))
        else:
            events.put(("taken", hotkey_id))

    def on_key(code, kind, info):
        if code == 0:
            key = ctypes.cast(info, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            down = kind in (0x0100, 0x0104)              # WM_KEYDOWN, WM_SYSKEYDOWN
            if down or kind in (0x0101, 0x0105):         # WM_KEYUP, WM_SYSKEYUP
                if not key.flags & 0x10:                 # skip keys Vaani itself sends (the paste)
                    held_keys.key(key.vkCode, down)
                if log_keys:  # to the console only, never to a file
                    events.put(("key", (key.vkCode, "down" if down else "up")))
        return user32.CallNextHookEx(None, code, kind, info)

    listen_for_hotkeys.hook_proc = HOOKPROC(on_key)  # keep a reference, or Python frees it
    if not user32.SetWindowsHookExW(13, listen_for_hotkeys.hook_proc,
                                    kernel32.GetModuleHandleW(None), 0):  # WH_KEYBOARD_LL
        events.put(("no-hook", 0))
    message = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
        if message.message == WM_HOTKEY:
            events.put(("pressed", message.wParam))


def set_clipboard(text):
    data = text.encode("utf-16-le") + b"\x00\x00"
    for _ in range(10):  # another program may have the clipboard open for a moment
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        raise OSError("The clipboard is busy; the text was not copied.")
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        pointer = kernel32.GlobalLock(handle)
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        user32.SetClipboardData(13, handle)  # CF_UNICODETEXT; Windows owns the memory now
    finally:
        user32.CloseClipboard()


def window_title(hwnd):
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buffer, 256)
    return buffer.value


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND),
                ("hwndMenuOwner", wintypes.HWND), ("hwndMoveSize", wintypes.HWND),
                ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]


user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
# Classic Windows text boxes (Notepad, WordPad, many forms) take a direct "paste" message.
TEXT_BOX_CLASSES = ("Edit", "RichEditD2DPT", "RICHEDIT50W", "RichEdit20W", "RichEdit20A")


def focused_text_box(window):
    # The text box that has the keyboard focus inside `window`, if it is a classic one.
    info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    thread = user32.GetWindowThreadProcessId(window, None)
    if not window or not user32.GetGUIThreadInfo(thread, ctypes.byref(info)) or not info.hwndFocus:
        return None
    name = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(info.hwndFocus, name, 64)
    return info.hwndFocus if name.value in TEXT_BOX_CLASSES else None


def paste_into(window):
    # Wait until Ctrl/Alt/Shift/Win are let go, or Ctrl+V would arrive as e.g. Ctrl+Alt+V.
    deadline = time.time() + 5
    while time.time() < deadline and any(is_down(vk) for vk in (0x10, 0x11, 0x12, 0x5B, 0x5C)):
        time.sleep(0.02)
    text_box = focused_text_box(window)
    if text_box:
        # No key presses needed: works even if a key is still held or a menu is open.
        user32.SendMessageW(text_box, 0x0302, 0, 0)  # WM_PASTE
        print(f"[paste] pasted straight into the text box of {window_title(window)!r}")
        return
    before = user32.GetForegroundWindow()
    if window and before != window:
        user32.SetForegroundWindow(window)
        time.sleep(0.1)
    now = user32.GetForegroundWindow()
    print(f"[paste] target {window_title(window)!r}, in front before {window_title(before)!r}, "
          f"now {window_title(now)!r}")
    if window and now != window:
        # Never type into a different window than the one you were in when you pressed the key.
        raise OSError("You switched windows, so nothing was pasted. The English is on the "
                      "clipboard: press Ctrl+V where you want it.")
    user32.keybd_event(0x11, 0, 0, 0)
    user32.keybd_event(VK_V, 0, 0, 0)
    user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(0x11, 0, KEYEVENTF_KEYUP, 0)


def to_wav(chunks):
    # Same format as transcribe.record_wav(): 16 kHz, mono, 16-bit.
    audio = np.concatenate(chunks) if chunks else np.zeros((0, 1), dtype=np.int16)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(vaani.SAMPLE_RATE)
        wav.writeframes(audio.tobytes())
    return buffer.getvalue()


CHIME = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sounds", "hotkey-start.wav")


def chime():
    # The start sound (sounds/hotkey-start.wav). Plays in the background; silent if the file is gone.
    if os.path.exists(CHIME):
        winsound.PlaySound(CHIME, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)


def level_of(samples):
    # Loudness of a bit of audio as 0..1 for the pill's little wave: room noise about 0, normal speech about 0.7.
    rms = float(np.sqrt(np.mean(np.square(samples.astype(np.float32))))) / 32768.0
    return min(1.0, max(0.0, (20 * np.log10(rms + 1e-9) + 56) / 44))


def process(mode, wav_bytes):
    # The existing pipeline, unchanged. Returns (toast text, English to paste or None).
    with open(vaani.LAST_RECORDING, "wb") as file:  # kept so a bad result can be replayed and checked
        file.write(wav_bytes)
    if vaani.is_silent(wav_bytes):
        return "I didn't hear anything. Try again.", None
    names = udhaar.book_names()  # customer names from the local book, as a hint for speech
    original, languages, heard_by = vaani.get_transcript(wav_bytes, names)
    if not original:
        return "I didn't hear any words. Try again.", None
    english, english_by = vaani.to_simple_english(original, names)
    print(f"\n[{', '.join(languages)} · speech: {heard_by}, English: {english_by}]")
    print(f"Original: {original}\nEnglish:  {english}")
    if mode == "text":
        return f"Pasted ({heard_by} → {english_by})", english
    entry = udhaar.extract_entry(original)  # raw transcript only
    problem = udhaar.entry_problem(entry)
    if problem:
        return problem, None
    name = udhaar.save_entry(entry, original)
    amount = f"₹{entry.amount:,.0f}" if entry.amount is not None else "everything owed"
    what = "on udhaar" if entry.type == "credit" else "paid back"
    print(f"Saved in {udhaar.LEDGER_FILE}: {name}, {amount} {what}")
    return f"Saved: {name}, {amount} {what}", None


# Short words for the small pill; the full message is still printed in the console window.
PILL_NOTES = (
    ("This doesn't look like an udhaar entry", "Not an udhaar entry. Nothing saved."),
    ("I heard a credit entry but no amount", "No amount heard. Nothing saved."),
    ("The whole bill was paid on the spot", "Bill fully paid. Nothing on udhaar."),
    ("You switched windows", "Window changed. Press Ctrl+V to paste."),
    ("Couldn't use the microphone", "Microphone not working. See the console."),
    ("The clipboard is busy", "Clipboard busy. Nothing pasted."),
)


def short_note(text):
    text = text.strip()
    for start, short in PILL_NOTES:
        if text.startswith(start):
            return short
    return text


class App:
    def __init__(self, text_key, udhaar_key, fake_mic=None, log_keys=False):
        self.hotkeys = {1: ("text", parse_hotkey(text_key)), 2: ("udhaar", parse_hotkey(udhaar_key))}
        self.names = {1: pretty_key(text_key), 2: pretty_key(udhaar_key)}
        self.fake_mic = fake_mic  # testing only: use this WAV file instead of the microphone
        self.log_keys = log_keys
        self.held_keys = HeldKeys()
        # Held-key hotkeys: the set of keys to hold, e.g. {"ctrl", "alt"}.
        self.hold_sets = {hotkey_id: frozenset(part.strip().lower() for part in key.split("+"))
                          for hotkey_id, key in ((1, text_key), (2, udhaar_key))
                          if self.hotkeys[hotkey_id][1][1] is None}
        if len(set(self.hold_sets.values())) < len(self.hold_sets):
            raise ValueError("The English and udhaar keys must be different.")
        self.last_key = None  # for --log-keys: skip the repeats Windows sends while a key is held
        self.events = queue.Queue()
        self.results = queue.Queue()
        self.recording = None  # (hotkey id, stream, chunks, start time, window) while a key is held
        self.busy = False
        self.fake_levels = None  # testing only: loudness of the fake clip, 20 per second
        if fake_mic:
            with wave.open(fake_mic, "rb") as clip:
                rate = clip.getframerate()
                samples = np.frombuffer(clip.readframes(clip.getnframes()), dtype=np.int16)
            step = max(1, rate // 20)
            self.fake_levels = [level_of(samples[i:i + step]) for i in range(0, len(samples) - step + 1, step)]
        overlay.dpi_aware()
        self.root = tk.Tk()
        self.root.withdraw()
        # The status pill just above the taskbar (see overlay.py).
        self.overlay = overlay.Overlay(self.root)

    # --- toast: a message in the pill above the taskbar; never takes the keyboard focus ---
    def toast(self, text, seconds=2.6):
        self.overlay.message(short_note(text), seconds)

    # --- recording ---
    def start(self, hotkey_id):
        if self.busy:
            self.toast("Still working on the last one…")
            return
        chunks = []
        stream = None
        self.overlay.level = 0.0

        def on_audio(data, frames, when, status):
            chunks.append(data.copy())
            self.overlay.level = level_of(data)  # the pill's wave follows your voice

        if not self.fake_mic:
            try:
                stream = sd.InputStream(samplerate=vaani.SAMPLE_RATE, channels=1, dtype="int16", callback=on_audio)
                stream.start()
            except sd.PortAudioError as error:
                self.toast(vaani.explain_failure(error).strip(), 5)
                return
        self.recording = (hotkey_id, stream, chunks, time.time(), user32.GetForegroundWindow())
        print(f"[hotkey] {self.names[hotkey_id]} pressed: recording")
        chime()
        if self.hotkeys[hotkey_id][1][1] is None and is_down(0x12):
            # Alt is held: tap an unused key code (0xE8) so letting go of Alt doesn't open the
            # window's menu or switch the keyboard language. Nothing is typed.
            user32.keybd_event(0xE8, 0, 0, 0)
            user32.keybd_event(0xE8, 0, KEYEVENTF_KEYUP, 0)
        self.overlay.listen(self.listen_text(hotkey_id))

    def listen_text(self, hotkey_id):
        return "Listening…" if self.hotkeys[hotkey_id][0] == "text" else "Udhaar: say the entry"

    def watch_key(self):
        # While recording: stop when the main key is let go, or at the 30-second limit.
        hotkey_id, stream, chunks, started, window = self.recording
        _, (_, vk, mod_vks) = self.hotkeys[hotkey_id]
        if self.fake_levels is not None:  # testing: move the pill's wave with the fake clip's loudness
            index = int((time.time() - started) * 20)
            self.overlay.level = float(self.fake_levels[index]) if index < len(self.fake_levels) else 0.0
        if vk is None and time.time() - started < SWITCH_SECONDS:
            # Ctrl+Alt held, then Shift added a moment later: that was meant as Ctrl+Shift+Alt.
            combo = self.held_keys.combo
            for other_id, wanted in self.hold_sets.items():
                if other_id != hotkey_id and wanted == combo and wanted > self.hold_sets[hotkey_id]:
                    print(f"[hotkey] {self.names[hotkey_id]} became {self.names[other_id]}")
                    hotkey_id = other_id
                    self.recording = (hotkey_id, stream, chunks, started, window)
                    _, (_, vk, mod_vks) = self.hotkeys[hotkey_id]
                    self.overlay.listen(self.listen_text(hotkey_id))
                    break
        if vk is None and self.held_keys.last_other > started:
            # Another key was pressed while holding: that was a shortcut, not speech. Drop it.
            self.recording = None
            self.overlay.level = 0.0
            if stream is not None:
                stream.stop()
                stream.close()
            self.overlay.hide()
            print(f"[hotkey] {self.names[hotkey_id]}: another key was pressed, so nothing was recorded")
            return
        still_held = all(is_down(m) for m in mod_vks) if vk is None else is_down(vk)
        if still_held and time.time() - started < MAX_SECONDS:
            return
        self.recording = None
        self.overlay.level = 0.0
        if stream is not None:
            stream.stop()
            stream.close()
        held = time.time() - started
        print(f"[hotkey] {self.names[hotkey_id]} released after {held:.1f}s")
        if held < MIN_SECONDS:
            note = f"Hold the keys while you speak (you held them {held:.1f}s)."
            print(note)
            self.toast(note)
            return
        if self.fake_mic:
            with open(self.fake_mic, "rb") as file:
                wav_bytes = file.read()
        else:
            wav_bytes = to_wav(chunks)
        self.busy = True
        mode = self.hotkeys[hotkey_id][0]
        self.overlay.think("Writing English…" if mode == "text" else "Saving the entry…")
        threading.Thread(target=self.work, args=(mode, wav_bytes, window), daemon=True).start()

    def work(self, mode, wav_bytes, window):
        # Runs in the background so the hotkeys and toasts stay responsive.
        try:
            note, english = process(mode, wav_bytes)
        except vaani.PROVIDER_ERRORS:
            note, english = vaani.ALL_BUSY_MESSAGE, None
        except Exception:
            traceback.print_exc()
            note, english = "Something went wrong. See the console window.", None
        self.results.put((note, english, window))

    def tick(self):
        try:
            while True:
                kind, hotkey_id = self.events.get_nowait()
                if kind == "taken":
                    print(f"Could not use {self.names[hotkey_id]}: another program already uses it. "
                          f"Pick another with --text-key / --udhaar-key.")
                elif kind == "registered":
                    print(f"[hotkey] {self.names[hotkey_id]} is ready.")
                elif kind == "no-hook":
                    print("Could not watch the keyboard, so held keys like Ctrl+Alt will not work. "
                          "Use a key instead, e.g. --text-key ctrl+alt+e --udhaar-key ctrl+alt+u")
                elif kind == "key":
                    vk, state = hotkey_id
                    if (vk, state) != self.last_key:
                        print(f"[key] {key_name(vk)} {state}")
                        self.last_key = (vk, state)
                elif self.recording is None:
                    self.start(hotkey_id)
        except queue.Empty:
            pass
        if self.recording is None:
            self.held_keys.forget_released()
            for hotkey_id, wanted in self.hold_sets.items():
                if self.held_keys.ready(wanted):
                    self.start(hotkey_id)
                    break
        if self.recording is not None:
            self.watch_key()
        try:
            note, english, window = self.results.get_nowait()
            self.busy = False
            print(note)
            if english:
                try:
                    set_clipboard(english)
                    paste_into(window)
                    self.overlay.hide()  # the English appearing is the sign it worked: nothing extra on screen
                except OSError as error:
                    self.toast(str(error), 3.2)
                    print(error)
            else:
                self.toast(note, 3.2)  # udhaar "Saved: …", or what went wrong
        except queue.Empty:
            pass
        self.root.after(POLL_MS, self.tick)

    def run(self):
        threading.Thread(target=listen_for_hotkeys, args=(self.hotkeys, self.events, self.held_keys, self.log_keys),
                         daemon=True).start()
        print(f"Vaani hotkey running. Hold {self.names[1]} to speak.")
        print("  Let go: the English is pasted where you are typing.")
        if self.names[1].split("+")[-1].startswith("f"):
            print(f"  On many laptops the F keys control brightness or sound: then hold Fn+{self.names[1]}.")
        print(f"  Hold {self.names[2]}, speak, let go: the entry is saved in the udhaar book.")
        if self.hold_sets:
            print("  Hold only those keys. Any other key pressed with them cancels the recording.")
        if self.log_keys:
            print("  Key log is on: every key press and release is shown here (not saved).")
        print("  Keep this window open. Press Ctrl+C here to stop.")
        # Tk's loop would otherwise swallow Ctrl+C on Windows.
        signal.signal(signal.SIGINT, lambda *_: self.root.after(0, self.root.quit))
        self.root.after(POLL_MS, self.tick)
        self.root.mainloop()
        self.overlay.close()
        print("\nStopped.")


# The one place the default keys are set. The startup text and --help are built from these.
TEXT_KEY = "ctrl+alt"          # hold for English
UDHAAR_KEY = "ctrl+shift+alt"  # hold for an udhaar entry
TEST_SECONDS = 3


def run_test():
    # --test: record 3 seconds from the microphone, show what was heard, paste nothing.
    try:
        device = sd.query_devices(kind="input")["name"]
    except (sd.PortAudioError, ValueError):
        sys.exit("No microphone found. Check Windows Settings > System > Sound > Input.")
    print(f"Microphone: {device}")
    print(f"Recording {TEST_SECONDS} seconds... speak now.")
    chime()
    audio = sd.rec(int(TEST_SECONDS * vaani.SAMPLE_RATE), samplerate=vaani.SAMPLE_RATE,
                   channels=1, dtype="int16")
    sd.wait()
    wav_bytes = to_wav([audio])
    path = os.path.join(tempfile.gettempdir(), "vaani_hotkey_test.wav")
    with open(path, "wb") as file:
        file.write(wav_bytes)
    print(f"Saved {path} ({len(wav_bytes):,} bytes, loudest sample {int(np.abs(audio).max())} of 32767)")
    if vaani.is_silent(wav_bytes):
        print("That sounded silent. Check the microphone, then try again.")
        return
    try:
        names = udhaar.book_names()
        original, languages, heard_by = vaani.get_transcript(wav_bytes, names)
        if not original:
            print("No words were heard.")
            return
        english, english_by = vaani.to_simple_english(original, names)
    except vaani.PROVIDER_ERRORS as error:
        print(vaani.explain_failure(error) or vaani.ALL_BUSY_MESSAGE)
        return
    print(f"[{', '.join(languages)} · speech: {heard_by}, English: {english_by}]")
    print(f"Transcript: {original}")
    print(f"English:    {english}")
    print("(Test mode: nothing was pasted.)")


def run_demo():
    # --demo: show the pill for a few seconds. Records nothing, sends nothing, pastes nothing.
    overlay.dpi_aware()
    root = tk.Tk()
    root.withdraw()
    view = overlay.Overlay(root)
    started = time.time()
    steps = [(0.0, lambda: (chime(), view.listen("Listening…"))),
             (5.2, lambda: view.think("Writing English…")),
             (7.6, view.hide),
             (9.0, root.quit)]
    for at, action in steps:
        root.after(int(at * 1000), action)

    def speak():
        # Quiet for a second (a flat line), then a made-up voice that rises and falls like speech.
        t = time.time() - started
        if t < 5.2:
            voice = 0.0 if t < 1.2 else max(0.0, 0.55 + 0.35 * np.sin(t * 7.1) * np.sin(t * 2.3) + 0.1 * np.sin(t * 17))
            view.level = min(1.0, voice)
            root.after(50, speak)
        else:
            view.level = 0.0

    speak()
    print("Demo: watch the bottom of the screen. Nothing is recorded or pasted.")
    root.mainloop()
    view.close()
    print("Demo done.")


def main():
    parser = argparse.ArgumentParser(description="Vaani hold-to-talk hotkeys (Windows).")
    parser.add_argument("--text-key", default=TEXT_KEY, help=f"dictate and paste (default {TEXT_KEY})")
    parser.add_argument("--udhaar-key", default=UDHAAR_KEY, help=f"save an udhaar entry (default {UDHAAR_KEY})")
    parser.add_argument("--test", action="store_true",
                        help="record 3 seconds, print the transcript and English, paste nothing")
    parser.add_argument("--log-keys", action="store_true",
                        help="print every key press and release (to find a key problem)")
    parser.add_argument("--demo", action="store_true",
                        help="show the on-screen pill for 9 seconds; records and pastes nothing")
    parser.add_argument("--fake-mic", metavar="WAV", help=argparse.SUPPRESS)  # testing without speaking
    args = parser.parse_args()
    if sys.platform != "win32":
        sys.exit("hotkey.py works on Windows only.")
    if args.test:
        run_test()
        return
    if args.demo:
        run_demo()
        return
    try:
        App(args.text_key, args.udhaar_key, args.fake_mic, args.log_keys).run()
    except ValueError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
