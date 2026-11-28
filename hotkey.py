"""Vaani hotkeys for Windows: hold a key, speak, let go.

  Ctrl+Alt+Space  dictate: the clean English is pasted into the window you are typing in
                  (and left on the clipboard).
  Ctrl+Alt+U      udhaar: the sentence is saved in the udhaar book (udhaar.json), with a
                  "Saved: name, amount" note.

Run:  python hotkey.py          (keep the window open; Ctrl+C to stop)
Options: --text-key "ctrl+alt+space"  --udhaar-key "ctrl+alt+u"

Uses the same pipeline as transcribe.py and udhaar.py; only the recording and the
paste are new here. Windows only. Not part of the Docker web app.
"""
import argparse
import ctypes
import io
import queue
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

import transcribe as vaani
import udhaar

MAX_SECONDS = 30  # same limit as the web page (Sarvam's quick API takes clips under 30 seconds)
MIN_SECONDS = 0.4  # shorter than this is treated as an accidental tap
POLL_MS = 30

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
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

WM_HOTKEY = 0x0312
MODIFIERS = {"ctrl": (0x0002, 0x11), "alt": (0x0001, 0x12), "shift": (0x0004, 0x10), "win": (0x0008, 0x5B)}
MOD_NOREPEAT = 0x4000
VK_V = 0x56
KEYEVENTF_KEYUP = 0x0002


def parse_hotkey(text):
    # "ctrl+alt+space" -> (RegisterHotKey modifier flags, the main key's code, the modifier key codes)
    *mods, key = [part.strip().lower() for part in text.split("+")]
    if not mods or any(mod not in MODIFIERS for mod in mods):
        raise ValueError(f"'{text}': use ctrl, alt, shift or win, then one key, e.g. ctrl+alt+space")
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


def is_down(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def listen_for_hotkeys(hotkeys, events):
    # Runs in its own thread: Windows sends hotkey presses to the thread that registered them.
    # Registered hotkeys are swallowed, so the key press doesn't also type into your window.
    for hotkey_id, (_, (flags, vk, _)) in hotkeys.items():
        if not user32.RegisterHotKey(None, hotkey_id, flags | MOD_NOREPEAT, vk):
            events.put(("taken", hotkey_id))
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


def paste_into(window):
    # Wait until Ctrl/Alt/Shift/Win are let go, or Ctrl+V would arrive as e.g. Ctrl+Alt+V.
    deadline = time.time() + 5
    while time.time() < deadline and any(is_down(vk) for vk in (0x10, 0x11, 0x12, 0x5B, 0x5C)):
        time.sleep(0.02)
    if window and user32.GetForegroundWindow() != window:
        user32.SetForegroundWindow(window)
        time.sleep(0.1)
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


def beep(frequency):
    threading.Thread(target=winsound.Beep, args=(frequency, 90), daemon=True).start()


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


class App:
    def __init__(self, text_key, udhaar_key, fake_mic=None):
        self.hotkeys = {1: ("text", parse_hotkey(text_key)), 2: ("udhaar", parse_hotkey(udhaar_key))}
        self.names = {1: text_key, 2: udhaar_key}
        self.fake_mic = fake_mic  # testing only: use this WAV file instead of the microphone
        self.events = queue.Queue()
        self.results = queue.Queue()
        self.recording = None  # (hotkey id, stream, chunks, start time, window) while a key is held
        self.busy = False
        self.root = tk.Tk()
        self.root.withdraw()
        self.toast_window = None

    # --- toast: a small note in the bottom-right corner that never takes the keyboard focus ---
    def toast(self, text, seconds=2.5):
        if self.toast_window is not None:
            self.toast_window.destroy()
        window = tk.Toplevel(self.root)
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        window.configure(bg="#1f5d3f")
        tk.Label(window, text=text, bg="#1f5d3f", fg="white", font=("Segoe UI", 11),
                 padx=16, pady=10, wraplength=360, justify="left").pack()
        window.update_idletasks()
        x = window.winfo_screenwidth() - window.winfo_reqwidth() - 24
        y = window.winfo_screenheight() - window.winfo_reqheight() - 72
        window.geometry(f"+{x}+{y}")
        hwnd = user32.GetParent(window.winfo_id()) or window.winfo_id()
        style = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        user32.SetWindowLongW(hwnd, -20, style | 0x08000000 | 0x00000080)  # NOACTIVATE | TOOLWINDOW
        self.toast_window = window
        window.after(int(seconds * 1000), lambda: self._close_toast(window))

    def _close_toast(self, window):
        if self.toast_window is window:
            window.destroy()
            self.toast_window = None

    # --- recording ---
    def start(self, hotkey_id):
        if self.busy:
            self.toast("Still working on the last one…")
            return
        chunks = []
        stream = None
        if not self.fake_mic:
            try:
                stream = sd.InputStream(samplerate=vaani.SAMPLE_RATE, channels=1, dtype="int16",
                                        callback=lambda data, frames, when, status: chunks.append(data.copy()))
                stream.start()
            except sd.PortAudioError as error:
                self.toast(vaani.explain_failure(error).strip(), 5)
                return
        self.recording = (hotkey_id, stream, chunks, time.time(), user32.GetForegroundWindow())
        beep(880)
        mode = self.hotkeys[hotkey_id][0]
        self.toast("● Recording… let go to finish" if mode == "text" else "● Udhaar: say the entry, then let go",
                   MAX_SECONDS)

    def watch_key(self):
        # While recording: stop when the main key is let go, or at the 30-second limit.
        hotkey_id, stream, chunks, started, window = self.recording
        _, (_, vk, _) = self.hotkeys[hotkey_id]
        if is_down(vk) and time.time() - started < MAX_SECONDS:
            return
        self.recording = None
        if stream is not None:
            stream.stop()
            stream.close()
        beep(660)
        held = time.time() - started
        if held < MIN_SECONDS:
            self.toast("Too short. Hold the keys while you speak.")
            return
        if self.fake_mic:
            with open(self.fake_mic, "rb") as file:
                wav_bytes = file.read()
        else:
            wav_bytes = to_wav(chunks)
        self.busy = True
        self.toast("Working…", 60)
        mode = self.hotkeys[hotkey_id][0]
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
                elif self.recording is None:
                    self.start(hotkey_id)
        except queue.Empty:
            pass
        if self.recording is not None:
            self.watch_key()
        try:
            note, english, window = self.results.get_nowait()
            self.busy = False
            if english:
                try:
                    set_clipboard(english)
                    paste_into(window)
                except OSError as error:
                    note = str(error)
            self.toast(note, 3.5)
            print(note)
        except queue.Empty:
            pass
        self.root.after(POLL_MS, self.tick)

    def run(self):
        threading.Thread(target=listen_for_hotkeys, args=(self.hotkeys, self.events), daemon=True).start()
        print("Vaani hotkeys are on.")
        print(f"  Hold {self.names[1]}, speak, let go: the English is pasted where you are typing.")
        print(f"  Hold {self.names[2]}, speak, let go: the entry is saved in the udhaar book.")
        print("  Keep this window open. Press Ctrl+C here to stop.")
        self.root.after(POLL_MS, self.tick)
        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            print("\nStopped.")


TEXT_KEY = "ctrl+alt+space"
TEXT_KEY_BACKUP = "ctrl+shift+space"  # used when another program already has Ctrl+Alt+Space


def is_free(text):
    # True if no other program has claimed this hotkey yet.
    flags, vk, _ = parse_hotkey(text)
    if not user32.RegisterHotKey(None, 99, flags | MOD_NOREPEAT, vk):
        return False
    user32.UnregisterHotKey(None, 99)
    return True


def main():
    parser = argparse.ArgumentParser(description="Vaani hold-to-talk hotkeys (Windows).")
    parser.add_argument("--text-key", help=f"dictate and paste (default {TEXT_KEY}, "
                                           f"or {TEXT_KEY_BACKUP} if that is taken)")
    parser.add_argument("--udhaar-key", default="ctrl+alt+u", help="save an udhaar entry (default ctrl+alt+u)")
    parser.add_argument("--fake-mic", metavar="WAV", help=argparse.SUPPRESS)  # testing without speaking
    args = parser.parse_args()
    if sys.platform != "win32":
        sys.exit("hotkey.py works on Windows only.")
    text_key = args.text_key
    if text_key is None:
        text_key = TEXT_KEY
        if not is_free(TEXT_KEY) and is_free(TEXT_KEY_BACKUP):
            print(f"Another program already uses {TEXT_KEY}, so dictation uses {TEXT_KEY_BACKUP} instead.")
            text_key = TEXT_KEY_BACKUP
    try:
        App(text_key, args.udhaar_key, args.fake_mic).run()
    except ValueError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
