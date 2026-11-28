"""The hotkey's on-screen waves: a see-through strip just above the Windows taskbar.

While you hold the hotkey, Vaani's waves (the rounded lobes from the logo) rise and fall with
your voice; when you are quiet they settle into a thin glowing line. A small pill above them
says what is happening: Listening, Writing English, Pasted.

Drawn with numpy and Windows' own layered windows (per-pixel transparency), so nothing extra
needs installing. Clicks go straight through the strip and it never takes the keyboard focus,
so the text still lands in the window you were typing in. Windows only.
"""
import ctypes
import math
import time
from ctypes import wintypes

import numpy as np

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

# Handles are 64-bit: say so, or ctypes cuts them to 32 bits and Windows crashes the call.
H = ctypes.c_void_p
for name, args, result in [
    ("GetDC", [H], H), ("ReleaseDC", [H, H], ctypes.c_int),
    ("CreateWindowExW", [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                         ctypes.c_int, ctypes.c_int, ctypes.c_int, H, H, H, H], H),
    ("DestroyWindow", [H], wintypes.BOOL), ("ShowWindow", [H, ctypes.c_int], wintypes.BOOL),
    ("SetWindowPos", [H, H, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT], wintypes.BOOL),
    ("UpdateLayeredWindow", [H, H, H, H, H, H, wintypes.DWORD, H, wintypes.DWORD], wintypes.BOOL),
    ("GetForegroundWindow", [], H), ("MonitorFromWindow", [H, wintypes.DWORD], H),
    ("GetMonitorInfoW", [H, H], wintypes.BOOL),
    ("DrawTextW", [H, wintypes.LPCWSTR, ctypes.c_int, H, wintypes.UINT], ctypes.c_int),
]:
    function = getattr(user32, name)
    function.argtypes, function.restype = args, result
for name, args, result in [
    ("CreateCompatibleDC", [H], H), ("DeleteDC", [H], wintypes.BOOL),
    ("CreateDIBSection", [H, H, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), H, wintypes.DWORD], H),
    ("SelectObject", [H, H], H), ("DeleteObject", [H], wintypes.BOOL),
    ("CreateFontW", [ctypes.c_int] * 5 + [wintypes.DWORD] * 8 + [wintypes.LPCWSTR], H),
    ("SetTextColor", [H, wintypes.DWORD], wintypes.DWORD), ("SetBkMode", [H, ctypes.c_int], ctypes.c_int),
    ("GdiFlush", [], wintypes.BOOL),
]:
    function = getattr(gdi32, name)
    function.argtypes, function.restype = args, result
kernel32.GetModuleHandleW.argtypes, kernel32.GetModuleHandleW.restype = [wintypes.LPCWSTR], H


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


def make_dib(width, height):
    # A 32-bit top-down bitmap we can write pixels into directly.
    header = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    bitmap = gdi32.CreateDIBSection(None, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
    return bitmap, bits


def dpi_aware():
    # Sharp pixels on scaled screens (125%, 150%). Must run before any window is made.
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2
    except (AttributeError, OSError):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            pass


# Colours from the Vaani logo: deep green and beige, with lighter greens for the layers.
INK = np.array([0.043, 0.200, 0.125], np.float32)       # #0b3320, the logo square
CREAM = np.array([0.965, 0.902, 0.800], np.float32)     # #f6e6cc, the logo wave
LAYERS = [  # back to front: colour, height, opacity, lobe offset, speed
    (np.array([0.118, 0.478, 0.298], np.float32), 1.00, 0.62, 0.00, 1.00),  # emerald
    (np.array([0.282, 0.788, 0.541], np.float32), 0.78, 0.58, 0.50, 1.35),  # mint
    (np.array([0.561, 0.827, 0.690], np.float32), 0.58, 0.55, 0.25, 0.80),  # sage
    (np.array([0.984, 0.933, 0.839], np.float32), 0.34, 0.92, 0.75, 1.10),  # cream core
]


def smoothstep(edge0, edge1, x):
    t = np.clip((x - edge0) / (edge1 - edge0), 0.0, 1.0)
    return t * t * (3 - 2 * t)


def over(planes, colour, alpha):
    # Paint `colour` with per-pixel `alpha` over premultiplied R, G, B, A planes (in place).
    keep = 1.0 - alpha
    for channel in range(3):
        plane = planes[channel]
        plane *= keep
        plane += alpha * colour[channel]
    planes[3] *= keep
    planes[3] += alpha


class Overlay:
    FRAME_MS = 16

    def __init__(self, tk_root):
        self.root = tk_root
        self.hwnd = user32.CreateWindowExW(
            0x80000 | 0x20 | 0x8 | 0x80 | 0x8000000,  # LAYERED | TRANSPARENT (click-through) | TOPMOST | TOOLWINDOW | NOACTIVATE
            "STATIC", "Vaani", 0x80000000, 0, 0, 1, 1, None, None, kernel32.GetModuleHandleW(None), None)
        self.screen_dc = user32.GetDC(None)
        self.memory_dc = gdi32.CreateCompatibleDC(self.screen_dc)
        self.bitmap, self.bits, self.size = None, None, (0, 0)
        self.text_cache = {}
        self.visible = False
        self.ticking = False
        self.level = 0.0          # live microphone level, 0..1 (set from the audio thread)
        self.shown_level = 0.0    # smoothed, what the waves draw
        self.mode = "idle"        # listen | think | message
        self.text = ""
        self.opacity = 0.0
        self.hide_at = None
        self.started = time.perf_counter()
        self.mode_changed = self.started

    # --- what the rest of the hotkey calls ---
    def listen(self, text="Listening…"):
        self._show("listen", text, None)

    def think(self, text="Writing English…"):
        self._show("think", text, None)

    def message(self, text, seconds=2.6):
        self._show("message", text, seconds)

    def close(self):
        user32.ShowWindow(self.hwnd, 0)
        user32.DestroyWindow(self.hwnd)
        if self.bitmap:
            gdi32.DeleteObject(self.bitmap)
        gdi32.DeleteDC(self.memory_dc)
        user32.ReleaseDC(None, self.screen_dc)

    # --- inside ---
    def _show(self, mode, text, seconds):
        if mode != self.mode:
            self.mode_changed = time.perf_counter()
        self.mode, self.text = mode, text
        self.hide_at = time.perf_counter() + seconds if seconds else None
        if not self.visible:
            self._place()
            self.visible = True
            self.opacity = 0.0
            user32.SetWindowPos(self.hwnd, H(-1), 0, 0, 0, 0, 0x10 | 0x2 | 0x1 | 0x40)  # topmost, no activate, show
        if not self.ticking:
            self.ticking = True
            self.root.after(0, self._tick)

    def _place(self):
        # The screen the user is working on: a strip centred just above its taskbar.
        monitor = user32.MonitorFromWindow(user32.GetForegroundWindow(), 1)  # nearest, else primary
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        user32.GetMonitorInfoW(monitor, ctypes.byref(info))
        work = info.rcWork
        scale = 1.0
        try:
            dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
            ctypes.windll.shcore.GetDpiForMonitor(H(monitor), 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
            scale = dpi_x.value / 96 or 1.0
        except (AttributeError, OSError):
            pass
        self.scale = scale
        width = int(min((work.right - work.left) * 0.62, 1040 * scale))
        height = int(176 * scale)
        self.origin = (work.left + (work.right - work.left - width) // 2, work.bottom - height - int(6 * scale))
        if (width, height) != self.size:
            if self.bitmap:
                gdi32.DeleteObject(self.bitmap)
            self.bitmap, self.bits = make_dib(width, height)
            gdi32.SelectObject(self.memory_dc, self.bitmap)
            self.size = (width, height)

    def _tick(self):
        now = time.perf_counter()
        if self.hide_at is not None and now >= self.hide_at:
            self.opacity = max(0.0, self.opacity - self.FRAME_MS / 260)   # fade out
        else:
            self.opacity = min(1.0, self.opacity + self.FRAME_MS / 180)   # fade in
        if self.opacity <= 0.0 and self.hide_at is not None and now >= self.hide_at:
            user32.ShowWindow(self.hwnd, 0)
            self.visible = self.ticking = False
            self.mode, self.hide_at = "idle", None
            return
        self._present(self.render(now - self.started))
        self.root.after(self.FRAME_MS, self._tick)

    def _present(self, planes):
        width, height = self.size
        bgra = np.empty((height, width, 4), np.uint8)
        for target, source in ((0, 2), (1, 1), (2, 0), (3, 3)):
            bgra[..., target] = np.minimum(planes[source] * 255.0 + 0.5, 255.0)
        ctypes.memmove(self.bits, bgra.ctypes.data, bgra.nbytes)
        position, size, source = wintypes.POINT(*self.origin), wintypes.SIZE(width, height), wintypes.POINT(0, 0)
        blend = BLENDFUNCTION(0, 0, 255, 1)  # AC_SRC_OVER, per-pixel alpha
        user32.UpdateLayeredWindow(self.hwnd, self.screen_dc, ctypes.byref(position), ctypes.byref(size),
                                   self.memory_dc, ctypes.byref(source), 0, ctypes.byref(blend), 2)

    # --- drawing ---
    def render(self, t):
        width, height = self.size
        s = self.scale
        canvas = np.zeros((4, height, width), np.float32)  # premultiplied R, G, B, A

        # How tall the waves are: your voice while listening, a soft shimmer while thinking.
        if self.mode == "listen":
            target = self.level
        elif self.mode == "think":
            target = 0.30 + 0.06 * math.sin(t * 3.0)
        else:
            target = 0.0
        speed = 0.45 if target > self.shown_level else 0.12  # rise fast, settle slowly
        self.shown_level += (target - self.shown_level) * speed
        self._draw_waves(canvas, t, self.shown_level, s)
        self._draw_pill(canvas, t, s)
        if self.opacity < 1.0:
            canvas *= self.opacity
        return canvas

    def _wave_field(self, x, t, level, layer, s, gap, centre_x):
        # The logo's wave: a row of rounded lobes, tallest in the middle, each one breathing.
        # Like the logo: a few big rounded lobes, the middle one tallest, smaller towards the ends.
        colour, height_scale, _, offset, speed = layer
        drift = (t * 40 * s) % gap if self.mode == "think" else 0.0  # thinking: the lobes travel
        count = int(x.size / gap / 2) + 2
        k = np.arange(-count, count + 1, dtype=np.float32)
        centres = np.float32(centre_x) + (k + offset - 0.5) * gap + drift
        envelope = np.exp(-((centres - centre_x) / (x.size * 0.17)) ** 2)
        bounce = 0.5 + 0.5 * np.sin(t * 3.4 * speed + k * 2.3 + offset * 9.0)
        heights = envelope * bounce * height_scale * level * 68 * s
        lobes = np.exp(-((x[None, :] - centres[:, None]) / (gap * 0.36)) ** 2)
        return (heights[:, None] * lobes).sum(axis=0)

    def _draw_waves(self, canvas, t, level, s):
        width, height = self.size
        centre_y = height - 62 * s
        gap = 96 * s
        x = np.arange(width, dtype=np.float32) + 0.5
        u = x / width
        fade = smoothstep(0.0, 0.2, u) * smoothstep(0.0, 0.2, 1.0 - u)  # the line melts away at both ends
        fields = [self._wave_field(x, t, level, layer, s, gap, width / 2) for layer in LAYERS]
        tallest = np.maximum.reduce(fields)
        glow = 14 * s
        # Only draw where something is: a thin full-width band for the resting line, and a tall
        # box just around the lobes. Keeps each frame to a few milliseconds.
        moving = np.nonzero(tallest > 0.6 * s)[0]
        boxes = []
        if moving.size:
            left, right = max(0, int(moving[0] - glow)), min(width, int(moving[-1] + glow) + 1)
            boxes.append((left, right, float(tallest.max()) + glow))
            if left > 0:
                boxes.append((0, left, 2 * s + glow))
            if right < width:
                boxes.append((right, width, 2 * s + glow))
        else:
            boxes.append((0, width, 2 * s + glow))
        for left, right, reach in boxes:
            top, bottom = max(0, int(centre_y - reach)), min(height, int(centre_y + reach) + 1)
            self._draw_wave_box(canvas[:, top:bottom, left:right], top, centre_y, s,
                                [f[left:right] for f in fields], tallest[left:right], fade[left:right], level)

    def _draw_wave_box(self, box, top, centre_y, s, fields, tallest, fade, level):
        dy = np.abs(np.arange(top, top + box.shape[1], dtype=np.float32)[:, None] + 0.5 - np.float32(centre_y))
        outside = np.maximum(dy - (tallest + 1.2 * s)[None, :], 0.0)
        # A faint dark-green shadow (shows on light windows) and a mint glow (shows on dark ones).
        over(box, INK, (0.16 * min(1.0, 0.3 + level * 2)) * np.exp(-(outside / (7 * s)) ** 2) * fade[None, :])
        over(box, LAYERS[1][0], 0.30 * np.exp(-(outside / (4 * s)) ** 2) * fade[None, :])
        last = len(LAYERS) - 1
        for index, (field, layer) in enumerate(zip(fields, LAYERS)):
            colour, _, opacity, _, _ = layer
            thickness = field + (1.15 * s if index == last else 0.0)  # the cream core is the resting line
            if index != last and float(thickness.max()) < 0.3:
                continue
            alpha = np.clip(thickness[None, :] - dy + 0.5, 0.0, 1.0)
            alpha *= (opacity * fade)[None, :]
            if index == last:  # brighter towards the middle line, like a lit core
                alpha *= 0.6 + 0.4 * np.clip(1.0 - dy / (thickness[None, :] + 1.0), 0.0, 1.0)
            over(box, colour, alpha)

    def _text_mask(self, text, pixels):
        # Windows draws the words (smooth, grey-scale edges); we use them as a stencil.
        key = (text, pixels)
        if key in self.text_cache:
            return self.text_cache[key]
        max_width = int(self.size[0] - 120 * self.scale)
        dc = gdi32.CreateCompatibleDC(self.screen_dc)
        font = gdi32.CreateFontW(-pixels, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 4, 0, "Segoe UI")  # 4: grey-scale smoothing
        gdi32.SelectObject(dc, font)
        rect = wintypes.RECT(0, 0, max_width, pixels * 2)
        flags = 0x20 | 0x800 | 0x8000  # single line, no & prefix, … at the end if too long
        user32.DrawTextW(dc, text, -1, ctypes.byref(rect), flags | 0x400)  # measure
        width, height = min(rect.right, max_width) + 2, rect.bottom + 2
        bitmap, bits = make_dib(width, height)
        gdi32.SelectObject(dc, bitmap)
        gdi32.SetTextColor(dc, 0xFFFFFF)
        gdi32.SetBkMode(dc, 1)
        rect = wintypes.RECT(1, 1, width - 1, height - 1)
        user32.DrawTextW(dc, text, -1, ctypes.byref(rect), flags)
        gdi32.GdiFlush()
        raw = np.frombuffer(ctypes.string_at(bits, width * height * 4), np.uint8).reshape(height, width, 4)
        mask = raw[..., :3].max(axis=2).astype(np.float32) / 255.0
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteObject(font)
        gdi32.DeleteDC(dc)
        if len(self.text_cache) > 40:
            self.text_cache.clear()
        self.text_cache[key] = mask
        return mask

    def _draw_pill(self, canvas, t, s):
        if not self.text:
            return
        width, height = self.size
        mask = self._text_mask(self.text, int(15 * s))
        glyph_w, pad, gap = 26 * s, 16 * s, 10 * s
        pill_w = min(width - 8 * s, pad * 2 + glyph_w + gap + mask.shape[1])
        pill_h = 40 * s
        settle = smoothstep(0.0, 1.0, np.float32(self.opacity))
        cx, cy = width / 2, 14 * s + pill_h / 2 + (1.0 - settle) * 8 * s  # rises into place
        x0, x1 = int(cx - pill_w / 2 - 14 * s), int(cx + pill_w / 2 + 14 * s)
        y0, y1 = max(0, int(cy - pill_h / 2 - 12 * s)), int(cy + pill_h / 2 + 16 * s)
        region = canvas[:, y0:y1, x0:x1]
        py = np.arange(y0, y1, dtype=np.float32)[:, None] + 0.5 - cy
        px = np.arange(x0, x1, dtype=np.float32)[None, :] + 0.5 - cx
        radius = pill_h / 2
        qx, qy = np.abs(px) - (pill_w / 2 - radius), np.abs(py) - (pill_h / 2 - radius)
        distance = np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - radius
        shadow_q = np.abs(py - 3 * s) - (pill_h / 2 - radius)
        shadow_d = np.hypot(np.maximum(qx, 0), np.maximum(shadow_q, 0)) + np.minimum(np.maximum(qx, shadow_q), 0) - radius
        over(region, np.zeros(3, np.float32), 0.28 * np.exp(-(np.maximum(shadow_d, 0) / (7 * s)) ** 2) * (shadow_d > -1))
        over(region, INK, np.clip(0.5 - distance, 0, 1) * 0.95)
        over(region, CREAM, np.clip(1.0 - np.abs(distance + 0.6), 0, 1) * 0.16)  # hairline edge

        # The logo's wave in the pill: it moves with your voice too.
        gx0 = cx - pill_w / 2 + pad
        gx = np.arange(int(gx0), int(gx0 + glyph_w) + 1, dtype=np.float32) + 0.5
        lift = 0.45 + 0.55 * min(1.0, self.shown_level * 1.6) if self.mode in ("listen", "think") else 0.55
        k = np.arange(5, dtype=np.float32)
        centres = gx0 + glyph_w * (0.1 + 0.2 * k)
        heights = np.array([0.32, 0.6, 1.0, 0.6, 0.32], np.float32) * 9 * s * lift
        heights *= 0.8 + 0.2 * np.sin(t * 6 + k * 1.3) if self.mode in ("listen", "think") else 1.0
        field = (heights[:, None] * np.exp(-((gx[None, :] - centres[:, None]) / (glyph_w * 0.085)) ** 2)).sum(0) + 1.4 * s
        gy = np.abs(np.arange(y0, y1, dtype=np.float32)[:, None] + 0.5 - cy)
        glyph = np.clip(field[None, :] - gy + 0.5, 0, 1)
        gx_start = int(gx0) - x0
        over(region[:, :, gx_start:gx_start + glyph.shape[1]], CREAM, glyph)

        # The words.
        tx = int(gx0 + glyph_w + gap) - x0
        ty = int(cy - mask.shape[0] / 2 + 0.5) - y0
        h_, w_ = mask.shape
        w_ = min(w_, region.shape[2] - tx)
        over(region[:, ty:ty + h_, tx:tx + w_], CREAM, mask[:, :w_])
