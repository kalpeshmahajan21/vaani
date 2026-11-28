"""The hotkey's on-screen waves: a see-through strip just above the Windows taskbar.

While you hold the hotkey, the Vaani logo's wave (one dark-green ribbon) rises and falls with
your voice; when you are quiet it settles into a thin line. A small pill above them
says what is happening: Listening, Writing English, Pasted.

Drawn with numpy and Windows' own layered windows (per-pixel transparency), so nothing extra
needs installing. Clicks go straight through the strip and it never takes the keyboard focus,
so the text still lands in the window you were typing in. Windows only.
"""
import ctypes
import math
import os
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
gdi32.AddFontResourceExW.argtypes, gdi32.AddFontResourceExW.restype = [wintypes.LPCWSTR, wintypes.DWORD, H], ctypes.c_int

# The web app's heading font, Lora Bold (fonts/, SIL Open Font License). Loaded for this program
# only, nothing is installed. If the file is missing, Windows' own Segoe UI is used.
FONT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "Lora-Bold.ttf")
FONT_FACE = "Lora" if os.path.exists(FONT_FILE) and gdi32.AddFontResourceExW(FONT_FILE, 0x10, None) else "Segoe UI"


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


# Colours from the Vaani logo, all dark greens, with the logo's beige for fine edges.
INK = np.array([0.043, 0.200, 0.125], np.float32)       # #0b3320, the logo square
FOREST = np.array([0.071, 0.306, 0.192], np.float32)    # #124e31, a step lighter
PINE = np.array([0.090, 0.271, 0.180], np.float32)      # #17452e, the back ribbon
CREAM = np.array([0.965, 0.902, 0.800], np.float32)     # #f6e6cc, the logo wave
MINT = np.array([0.620, 0.890, 0.730], np.float32)      # #9ee3ba, the moving shine
FRONT_DARK = np.array([0.016, 0.110, 0.067], np.float32)   # #041c11, the shaded underside
FRONT_LIGHT = np.array([0.204, 0.580, 0.380], np.float32)  # #349461, where the light falls
BACK_DARK = np.array([0.012, 0.075, 0.047], np.float32)
BACK_LIGHT = np.array([0.090, 0.330, 0.210], np.float32)
GLOSS = np.array([0.900, 0.980, 0.920], np.float32)        # the glassy highlight

# The logo's wave outline, measured from static/favicon.svg: one ribbon, mirrored top and bottom,
# a tall bump in the middle, a medium bump each side, a small bump near each end.
BUMPS_AT = np.array([-0.88, -0.5, 0.0, 0.5, 0.88], np.float32)   # -1 is the left end, +1 the right
BUMPS_HEIGHT = np.array([0.36, 0.47, 0.85, 0.47, 0.36], np.float32)
BUMPS_WIDTH = np.array([0.10, 0.12, 0.18, 0.12, 0.10], np.float32)
BUMPS_BASE = 0.16


def logo_wave(u, bounce):
    # Half-thickness of the logo ribbon at positions u (-1..1); `bounce` scales each of the five bumps.
    bumps = (BUMPS_HEIGHT * bounce)[:, None] * np.exp(-((u[None, :] - BUMPS_AT[:, None]) / BUMPS_WIDTH[:, None]) ** 2)
    return np.sqrt(np.clip(1.0 - u * u, 0.0, 1.0)) * (bumps.sum(axis=0) + BUMPS_BASE)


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


def paint(planes, colours, alpha):
    # Like over(), but the colour changes per pixel: colours is (3, h, w).
    keep = 1.0 - alpha
    for channel in range(3):
        plane = planes[channel]
        plane *= keep
        plane += alpha * colours[channel]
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

    def hide(self):
        # Fade away now, keeping what is on screen while it fades.
        if self.visible:
            self.hide_at = time.perf_counter()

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
        width = int(min((work.right - work.left) * 0.34, 560 * scale))
        height = int(118 * scale)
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

    def _bounce(self, t, phase):
        # How much each of the five bumps is lifted right now. Speaking: each bump breathes on its
        # own beat, so the ribbon moves but keeps the logo's outline. Thinking: a slow ripple
        # travels from the middle outwards.
        k = np.arange(5, dtype=np.float32)
        if self.mode == "think":
            return 0.72 + 0.28 * np.sin(t * 4.2 - np.abs(BUMPS_AT) * 5.0 + phase)
        return 0.66 + 0.34 * np.sin(t * (5.1 + k * 0.9) + k * 2.1 + phase)

    def _draw_waves(self, canvas, t, level, s):
        width, height = self.size
        centre_y = height - 34 * s
        x = np.arange(width, dtype=np.float32) + 0.5
        u = (x - width / 2) / (width * 0.40)    # the ribbon covers the middle 80 % of the strip
        edge = x / width
        fade = smoothstep(0.0, 0.18, edge) * smoothstep(0.0, 0.18, 1.0 - edge)  # the line melts away at both ends
        rest = 1.1 * s                           # half-thickness of the quiet line
        tall = 24 * s * level                    # how far the middle bump reaches
        back = rest * 0.9 + tall * 1.07 * logo_wave(u, self._bounce(t, 1.7))
        front = rest + tall * logo_wave(u, self._bounce(t, 0.0))
        reach = np.maximum(back, front)
        glow = 10 * s
        # Only draw where something is: the tall box around the ribbon, thin bands for the line.
        moving = np.nonzero(reach > 1.6 * s)[0]
        boxes = []
        if moving.size:
            left, right = max(0, int(moving[0] - glow)), min(width, int(moving[-1] + glow) + 1)
            boxes.append((left, right, float(reach.max()) + glow))
            if left > 0:
                boxes.append((0, left, rest + glow))
            if right < width:
                boxes.append((right, width, rest + glow))
        else:
            boxes.append((0, width, rest + glow))
        for left, right, box_reach in boxes:
            top, bottom = max(0, int(centre_y - box_reach)), min(height, int(centre_y + box_reach) + 1)
            self._draw_wave_box(canvas[:, top:bottom, left:right], top, centre_y, s,
                                back[left:right], front[left:right], fade[left:right], x[left:right], t)

    def _draw_wave_box(self, box, top, centre_y, s, back, front, fade, x, t):
        rows = np.arange(top, top + box.shape[1], dtype=np.float32)[:, None] + 0.5 - np.float32(centre_y)
        fade = fade[None, :]
        # The ribbon floats: a soft shadow a few pixels below it.
        drop = np.abs(rows - 4 * s) - front[None, :]
        over(box, INK, 0.16 * np.exp(-(np.maximum(drop, 0.0) / (5 * s)) ** 2) * fade)
        # Behind: a second, darker ribbon, slightly out of step, for depth.
        width = float(self.size[0])
        sweep = (t * 0.42) % 1.6 - 0.3                     # the shine glides across every ~4 s
        shine = 0.55 + 0.45 * np.exp(-((x / width - sweep) / 0.08) ** 2)[None, :]
        self._tube(box, rows, back[None, :], BACK_DARK, BACK_LIGHT, 0.75 * fade, shine * 0.35)
        # In front: the logo's ribbon as a glossy tube, lit from above.
        self._tube(box, rows, front[None, :], FRONT_DARK, FRONT_LIGHT, fade, shine)

    def _tube(self, box, rows, half, dark, light, alpha, gloss):
        # Shade the ribbon like a rounded, glassy tube: lit on top, deep green underneath, a bright
        # highlight along the upper edge and a faint mint rim below. This is what makes it look 3D.
        inside = np.clip(half - np.abs(rows) + 0.5, 0.0, 1.0)
        if float(inside.max()) <= 0.0:
            return
        n = np.clip(rows / (half + 0.5), -1.0, 1.0)        # -1 at the top edge, +1 at the bottom
        facing = np.sqrt(1.0 - n * n)                       # 1 where the tube faces you
        lit = np.clip(-0.55 * n + 0.83 * facing, 0.0, 1.0)  # light from above and in front
        colour = dark[:, None, None] + (light - dark)[:, None, None] * lit[None] ** 1.4
        paint(box, colour, inside * alpha)
        highlight = np.clip(-0.29 * n + 0.96 * facing, 0.0, 1.0) ** 36 * (n < 0.2)
        over(box, GLOSS, inside * highlight * 0.85 * gloss * alpha)
        rim = (1.0 - facing) ** 3 * (n > 0)
        over(box, MINT, inside * rim * 0.35 * alpha)

    def _text_mask(self, text, pixels):
        # Windows draws the words (smooth, grey-scale edges); we use them as a stencil.
        key = (text, pixels)
        if key in self.text_cache:
            return self.text_cache[key]
        max_width = int(self.size[0] - 90 * self.scale)
        dc = gdi32.CreateCompatibleDC(self.screen_dc)
        font = gdi32.CreateFontW(-pixels, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 4, 0, FONT_FACE)  # 4: grey-scale smoothing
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
        mask = self._text_mask(self.text, int(14.5 * s))
        glyph_w, pad, gap = 22 * s, 13 * s, 8 * s
        pill_w = min(width - 8 * s, pad * 2 + glyph_w + gap + mask.shape[1])
        pill_h = 34 * s
        settle = smoothstep(0.0, 1.0, np.float32(self.opacity))
        cx, cy = width / 2, 10 * s + pill_h / 2 + (1.0 - settle) * 8 * s  # rises into place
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
        bounce = self._bounce(t, 0.6) if self.mode in ("listen", "think") else np.ones(5, np.float32)
        field = logo_wave((gx - gx0) / glyph_w * 2 - 1, bounce) * 11 * s * lift + 0.8 * s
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
