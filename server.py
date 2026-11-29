#!/usr/bin/env python3
"""
Penguink - use an iPad / Android tablet / phone with a pen as a low-latency
drawing tablet for Linux.

 * Pen input -> kernel uinput virtual pen tablet (pressure, tilt, eraser,
   barrel button). Works on X11 *and* Wayland, in every app (Krita, GIMP,
   Xournal++, Inkscape, ...).
 * Screen region -> tablet as H.264 video (Wayland, when the tablet can decode
   it with WebCodecs and an encoder is installed) or JPEG frames, with strict
   back-pressure (never more than 2 frames in flight; frames are only encoded
   when the tablet has room), so the picture can't fall behind and pile up
   latency the way video-queue based tools do.
 * The tablet draws a local "ink preview" under the pen instantly and erases
   it as soon as a real frame containing those pen events arrives, so the
   stroke feels instant even when the network is slow.

Install:   pip install aiohttp evdev mss pillow      (optional: simplejpeg)
Run:       python3 server.py --monitor 1
Then open  http://<this-pc-ip>:8765  on the tablet.
"""
import argparse
import functools
import builtins
print = functools.partial(builtins.print, flush=True)
import asyncio
import io
import json
import os
import queue
import socket
import struct
import sys
import threading
import time
import zlib
from pathlib import Path

from aiohttp import web, WSMsgType
from evdev import UInput, AbsInfo, ecodes as e

__version__ = "0.5.1"
HERE = Path(__file__).resolve().parent
if (HERE / "vendor").is_dir():  # the .deb bundles libraries Ubuntu doesn't package (mss)
    sys.path.insert(0, str(HERE / "vendor"))

# ---------------------------------------------------------------- pen device
PEN_PKT = struct.Struct("<BBHHHbbI")  # type, flags, x, y, pressure, tiltx, tilty, seq
F_TOUCH, F_HOVER, F_BARREL, F_ERASER = 1, 2, 4, 8
SCALE = 8  # sub-pixel precision of the virtual tablet


class VirtualPen:
    def __init__(self, desktop, region):
        self.dl, self.dt, self.dw, self.dh = desktop
        self.rx, self.ry, self.rw, self.rh = region
        caps = {
            e.EV_KEY: [e.BTN_TOOL_PEN, e.BTN_TOOL_RUBBER, e.BTN_TOUCH,
                       e.BTN_STYLUS, e.BTN_STYLUS2],
            e.EV_ABS: [
                (e.ABS_X, AbsInfo(0, 0, self.dw * SCALE - 1, 0, 0, 40)),
                (e.ABS_Y, AbsInfo(0, 0, self.dh * SCALE - 1, 0, 0, 40)),
                (e.ABS_PRESSURE, AbsInfo(0, 0, 4095, 0, 0, 0)),
                (e.ABS_TILT_X, AbsInfo(0, -90, 90, 0, 0, 57)),
                (e.ABS_TILT_Y, AbsInfo(0, -90, 90, 0, 0, 57)),
            ],
        }
        try:
            self.ui = UInput(caps, name="Penguink Pen", vendor=0x056A,
                             product=0x5BB, version=1,
                             input_props=[e.INPUT_PROP_POINTER])
        except PermissionError:
            sys.exit("Cannot open /dev/uinput. See README (udev rule / input group).")
        self.tool = None  # BTN_TOOL_PEN / BTN_TOOL_RUBBER / None
        self.touch = False
        self.barrel = False
        self.last_seq = 0
        self.map_screen = False  # True: compositor maps the pen to the shared monitor only

    def handle(self, buf):
        _, flags, x, y, p, tx, ty, seq = PEN_PKT.unpack(buf)
        ui = self.ui
        in_range = bool(flags & (F_TOUCH | F_HOVER))
        want_tool = (e.BTN_TOOL_RUBBER if flags & F_ERASER else e.BTN_TOOL_PEN) if in_range else None
        touching = bool(flags & F_TOUCH)

        if want_tool != self.tool:
            if self.touch:  # lift before switching tool
                ui.write(e.EV_KEY, e.BTN_TOUCH, 0)
                ui.write(e.EV_ABS, e.ABS_PRESSURE, 0)
                self.touch = False
            if self.tool:
                ui.write(e.EV_KEY, self.tool, 0)
                ui.syn()
            self.tool = want_tool
            if want_tool is None:
                self.last_seq = seq
                return
            ui.write(e.EV_KEY, want_tool, 1)

        # map normalized region coords -> desktop coords -> device units
        ax, ay = self.to_abs(x / 65535, y / 65535)
        ui.write(e.EV_ABS, e.ABS_X, ax)
        ui.write(e.EV_ABS, e.ABS_Y, ay)
        ui.write(e.EV_ABS, e.ABS_TILT_X, tx)
        ui.write(e.EV_ABS, e.ABS_TILT_Y, ty)
        ui.write(e.EV_ABS, e.ABS_PRESSURE, (p >> 4) if touching else 0)
        barrel = bool(flags & F_BARREL)
        if barrel != self.barrel:
            ui.write(e.EV_KEY, e.BTN_STYLUS, int(barrel))
            self.barrel = barrel
        if touching != self.touch:
            ui.write(e.EV_KEY, e.BTN_TOUCH, int(touching))
            self.touch = touching
        ui.syn()
        self.last_seq = seq

    def to_abs(self, nx, ny):
        """normalized position on the shared screen -> device units"""
        if self.map_screen:
            ax, ay = nx * self.dw, ny * self.dh
        else:
            ax, ay = (self.rx - self.dl) + nx * self.rw, (self.ry - self.dt) + ny * self.rh
        return (max(0, min(int(ax * SCALE), self.dw * SCALE - 1)),
                max(0, min(int(ay * SCALE), self.dh * SCALE - 1)))

    def release(self):
        if self.touch:
            self.ui.write(e.EV_KEY, e.BTN_TOUCH, 0)
            self.ui.write(e.EV_ABS, e.ABS_PRESSURE, 0)
            self.touch = False
        if self.tool:
            self.ui.write(e.EV_KEY, self.tool, 0)
            self.tool = None
        self.ui.syn()


# ---------------------------------------------------------------- fingers
REL_WHEEL_HI_RES = getattr(e, "REL_WHEEL_HI_RES", 0x0B)
REL_HWHEEL_HI_RES = getattr(e, "REL_HWHEEL_HI_RES", 0x0C)
CTRL, SHIFT = e.KEY_LEFTCTRL, e.KEY_LEFTSHIFT

# per app: how two-finger pan and pinch-zoom are turned into mouse input
#   pan:  ("drag", modifiers, button) or ("scroll", modifiers)
#   zoom: (modifiers,)  -> mouse wheel with these keys held
PRESETS = {
    "blender": {"pan": ("drag", [SHIFT], e.BTN_MIDDLE), "zoom": [], "redo": [CTRL, SHIFT]},
    "krita":   {"pan": ("drag", [], e.BTN_MIDDLE), "zoom": [], "redo": [CTRL, SHIFT]},
    "gimp":    {"pan": ("drag", [], e.BTN_MIDDLE), "zoom": [CTRL], "redo": [CTRL, SHIFT]},
    "scroll":  {"pan": ("scroll", []), "zoom": [CTRL], "redo": [CTRL, SHIFT]},
}


def button_keymap(key_z):
    """Key names for the programmable buttons -> evdev codes. evdev codes are physical (US)
    positions: letters follow the desktop layout's z/y swap, symbols are US key positions."""
    k = {c: getattr(e, f"KEY_{c.upper()}") for c in "abcdefghijklmnopqrstuvwxyz"}
    if key_z == e.KEY_Y:
        k["z"], k["y"] = e.KEY_Y, e.KEY_Z
    for d in "0123456789":
        k[d], k["num" + d] = getattr(e, f"KEY_{d}"), getattr(e, f"KEY_KP{d}")
    for i in range(1, 13):
        k[f"f{i}"] = getattr(e, f"KEY_F{i}")
    k.update(ctrl=e.KEY_LEFTCTRL, shift=e.KEY_LEFTSHIFT, alt=e.KEY_LEFTALT, altgr=e.KEY_RIGHTALT,
             super=e.KEY_LEFTMETA, rctrl=e.KEY_RIGHTCTRL, rshift=e.KEY_RIGHTSHIFT, space=e.KEY_SPACE,
             tab=e.KEY_TAB, enter=e.KEY_ENTER, esc=e.KEY_ESC, backspace=e.KEY_BACKSPACE,
             delete=e.KEY_DELETE, insert=e.KEY_INSERT, home=e.KEY_HOME, end=e.KEY_END,
             pageup=e.KEY_PAGEUP, pagedown=e.KEY_PAGEDOWN, up=e.KEY_UP, down=e.KEY_DOWN,
             left=e.KEY_LEFT, right=e.KEY_RIGHT, menu=e.KEY_COMPOSE, minus=e.KEY_MINUS, equal=e.KEY_EQUAL,
             numplus=e.KEY_KPPLUS, numminus=e.KEY_KPMINUS, numstar=e.KEY_KPASTERISK,
             numslash=e.KEY_KPSLASH, numdot=e.KEY_KPDOT, numenter=e.KEY_KPENTER)
    k.update({"-": e.KEY_MINUS, "=": e.KEY_EQUAL, "[": e.KEY_LEFTBRACE, "]": e.KEY_RIGHTBRACE,
              ";": e.KEY_SEMICOLON, "'": e.KEY_APOSTROPHE, ",": e.KEY_COMMA, ".": e.KEY_DOT,
              "/": e.KEY_SLASH, "\\": e.KEY_BACKSLASH, "`": e.KEY_GRAVE})
    for alias, name in [("control", "ctrl"), ("cmd", "super"), ("meta", "super"), ("win", "super"),
                        ("escape", "esc"), ("return", "enter"), ("del", "delete"), ("ins", "insert"),
                        ("pgup", "pageup"), ("pgdn", "pagedown")]:
        k[alias] = k[name]
    return k


QWERTZ = {"de", "at", "ch", "si", "hr", "cz", "sk", "hu", "rs", "ba", "me", "li", "lu"}


def detect_layout():
    """First keyboard layout of the desktop session (KDE, GNOME, then system default)."""
    try:  # KDE
        for line in (Path.home() / ".config" / "kxkbrc").read_text().splitlines():
            if line.startswith("LayoutList="):
                return line.split("=", 1)[1].split(",")[0].strip()
    except OSError:
        pass
    try:  # GNOME
        import subprocess
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.input-sources", "sources"],
                             capture_output=True, text=True, timeout=2).stdout
        if "'xkb', '" in out:
            return out.split("'xkb', '", 1)[1].split("'")[0].split("+")[0]
    except Exception:
        pass
    return os.environ.get("XKB_DEFAULT_LAYOUT", "us").split(",")[0]


class Fingers:
    """Two-finger gestures -> virtual mouse/keyboard, or raw multitouch passthrough."""

    def __init__(self, pen, layout="us"):
        # evdev codes are physical positions (US names); find the one that types "z" here
        self.key_z = e.KEY_Y if layout.split("(")[0] in QWERTZ else e.KEY_Z
        self.pen = pen
        W, H = pen.dw * SCALE, pen.dh * SCALE
        self.absm = UInput({
            e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
            e.EV_ABS: [(e.ABS_X, AbsInfo(0, 0, W - 1, 0, 0, 0)), (e.ABS_Y, AbsInfo(0, 0, H - 1, 0, 0, 0))],
            e.EV_REL: [e.REL_WHEEL, e.REL_HWHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES],
        }, name="Penguink Pointer")
        self.relm = UInput({e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
                            e.EV_REL: [e.REL_X, e.REL_Y]}, name="Penguink Mouse")
        # a full key range (KEY_ESC..KEY_MICMUTE) so udev tags it ID_INPUT_KEYBOARD and the
        # desktop treats it as a real keyboard, not as a bare "device with a few keys"
        self.kbd = UInput({e.EV_KEY: list(range(e.KEY_ESC, e.KEY_MICMUTE + 1))}, name="Penguink Keyboard")
        self.kbd_lock = threading.RLock()
        self.kcount = {}    # key -> how many things hold it down (gesture, buttons)
        self.keymap = button_keymap(self.key_z)
        self.btn_held = {}  # button id -> keys it holds down
        self.btnq = queue.Queue()   # button actions run in order on their own thread
        threading.Thread(target=self._button_worker, daemon=True).start()
        self.touch = None
        self.preset = PRESETS["blender"]
        self.held = []      # keys/buttons currently held for a gesture
        self.acc = {"z": 0.0, "v": 0.0, "h": 0.0, "dx": 0.0, "dy": 0.0}
        self.vacc = {"z": 0, "v": 0, "h": 0}
        self.speed = 1.0
        self.slots = {}

    def _move_abs(self, x, y):
        ax, ay = self.pen.to_abs(x, y)
        self.absm.write(e.EV_ABS, e.ABS_X, ax)
        self.absm.write(e.EV_ABS, e.ABS_Y, ay)
        self.absm.syn()

    def _key(self, k, down):
        """Press/release with a count, so a key held by a button stays down while a gesture or
        another button presses and releases it too."""
        with self.kbd_lock:
            n = self.kcount.get(k, 0) + (1 if down else -1)
            if n < 0:
                return
            self.kcount[k] = n
            if n == (1 if down else 0):
                self.kbd.write(e.EV_KEY, k, int(down))
                self.kbd.syn()

    def _keys(self, keys, down):
        for k in (keys if down else reversed(keys)):
            self._key(k, down)

    def _wheel(self, axis, amount, mods):
        """amount in 'clicks' (float). Sends hi-res + whole clicks."""
        hi = REL_WHEEL_HI_RES if axis == "v" else REL_HWHEEL_HI_RES
        lo = e.REL_WHEEL if axis == "v" else e.REL_HWHEEL
        key = "z" if mods is not None else axis
        self.acc[key] += amount * 120
        v = int(self.acc[key])
        if not v:
            return
        self.acc[key] -= v
        self.vacc[key] += v
        clicks = int(self.vacc[key] / 120)
        self.vacc[key] -= clicks * 120
        self.absm.write(e.EV_REL, hi, v)
        if clicks:
            self.absm.write(e.EV_REL, lo, clicks)
        self.absm.syn()

    def _shortcut(self, keys):
        """Type a shortcut like a person: each key its own event, with small pauses, so apps
        that read the modifier state separately (Blender) see Ctrl held when Z arrives."""
        with self.kbd_lock:
            for k in keys:
                self._key(k, True)
                time.sleep(0.02)
            time.sleep(0.03)
            for k in reversed(keys):
                self._key(k, False)
                time.sleep(0.02)

    def parse_keys(self, text):
        """'ctrl+shift+z' -> evdev codes, or None if a name is unknown."""
        names = [n for n in str(text).lower().replace(" ", "").split("+") if n]
        codes = [self.keymap.get(n) for n in names]
        return codes if codes and None not in codes else None

    def button(self, m):
        """Programmable button: a = tap (press + release), down, up."""
        codes = self.parse_keys(m.get("keys", ""))
        if m.get("a") in ("tap", "down", "up") and (codes or m.get("a") == "up"):
            self.btnq.put((m["a"], str(m.get("id")), codes))

    def _button_worker(self):
        while True:
            a, bid, codes = self.btnq.get()
            if a == "tap":
                self._shortcut(codes)
            elif a == "down" and bid not in self.btn_held:
                self.btn_held[bid] = codes
                for k in codes:        # modifiers first, like a person, so apps see them held
                    self._key(k, True)
                    time.sleep(0.015)
            elif a == "up":
                self._keys(self.btn_held.pop(bid, []), False)
            elif a == "reset":
                for held in self.btn_held.values():
                    self._keys(held, False)
                self.btn_held.clear()

    def release_all(self):
        for kind, code in reversed(self.held):
            if kind == "btn":
                self.relm.write(e.EV_KEY, code, 0)
                self.relm.syn()
            else:
                self._keys([code], False)
        self.held = []
        self.btnq.put(("reset", None, None))   # queued: runs after any button action still pending

    def gesture(self, m):
        k = m["k"]
        p = self.preset
        if k == "start":
            self.pen.release()
            self.release_all()
            self._move_abs(m["x"], m["y"])
            for a in self.acc:
                self.acc[a] = 0.0
            if m["mode"] == "zoom":
                self._keys(p["zoom"], True)
                self.held += [("key", c) for c in p["zoom"]]
            elif p["pan"][0] == "drag":
                _, mods, btn = p["pan"]
                self._keys(mods, True)
                self.held += [("key", c) for c in mods]
                self.relm.write(e.EV_KEY, btn, 1)
                self.relm.syn()
                self.held.append(("btn", btn))
            else:
                mods = p["pan"][1]
                self._keys(mods, True)
                self.held += [("key", c) for c in mods]
            self.mode = m["mode"]
        elif k == "move":
            if self.mode == "zoom":
                self._wheel("v", m["z"] / 0.12, mods=p["zoom"])  # ~12% scale change per click
            elif p["pan"][0] == "drag":
                self.acc["dx"] += m["dx"] * self.pen.rw * self.speed
                self.acc["dy"] += m["dy"] * self.pen.rh * self.speed
                ix, iy = int(self.acc["dx"]), int(self.acc["dy"])
                if ix or iy:
                    self.acc["dx"] -= ix
                    self.acc["dy"] -= iy
                    self.relm.write(e.EV_REL, e.REL_X, ix)
                    self.relm.write(e.EV_REL, e.REL_Y, iy)
                    self.relm.syn()
            else:  # scroll: content follows fingers
                self._wheel("v", m["dy"] * self.pen.rh / 40 * self.speed, None)
                self._wheel("h", -m["dx"] * self.pen.rw / 40 * self.speed, None)
        elif k == "end":
            self.release_all()
        elif k == "tap":
            print(f"{m['n']}-finger tap -> {'undo' if m['n'] == 2 else 'redo'}")
            keys = [CTRL] if m["n"] == 2 else p["redo"]
            threading.Thread(target=self._shortcut, args=(keys + [self.key_z],), daemon=True).start()

    # ---- raw multitouch for apps with native pinch/pan support
    def raw(self, m):
        if self.touch is None:
            W, H = self.pen.dw * SCALE, self.pen.dh * SCALE
            self.touch = UInput({
                e.EV_KEY: [e.BTN_TOUCH],
                e.EV_ABS: [
                    (e.ABS_X, AbsInfo(0, 0, W - 1, 0, 0, 0)), (e.ABS_Y, AbsInfo(0, 0, H - 1, 0, 0, 0)),
                    (e.ABS_MT_SLOT, AbsInfo(0, 0, 9, 0, 0, 0)),
                    (e.ABS_MT_TRACKING_ID, AbsInfo(0, 0, 65535, 0, 0, 0)),
                    (e.ABS_MT_POSITION_X, AbsInfo(0, 0, W - 1, 0, 0, 0)),
                    (e.ABS_MT_POSITION_Y, AbsInfo(0, 0, H - 1, 0, 0, 0)),
                ]}, name="Penguink Touch", input_props=[e.INPUT_PROP_DIRECT])
            self.tid = 0
        ui = self.touch
        slot = int(m["id"]) % 10
        ui.write(e.EV_ABS, e.ABS_MT_SLOT, slot)
        if m["down"]:
            if slot not in self.slots:
                self.tid = (self.tid + 1) % 65535
                self.slots[slot] = self.tid
                ui.write(e.EV_ABS, e.ABS_MT_TRACKING_ID, self.tid)
            ax, ay = self.pen.to_abs(m["x"], m["y"])
            ui.write(e.EV_ABS, e.ABS_MT_POSITION_X, ax)
            ui.write(e.EV_ABS, e.ABS_MT_POSITION_Y, ay)
            ui.write(e.EV_ABS, e.ABS_X, ax)
            ui.write(e.EV_ABS, e.ABS_Y, ay)
        else:
            self.slots.pop(slot, None)
            ui.write(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
        ui.write(e.EV_KEY, e.BTN_TOUCH, int(bool(self.slots)))
        ui.syn()


# ---------------------------------------------------------------- capture
def make_encoder(quality):
    try:
        import simplejpeg  # libjpeg-turbo, ~2-3x faster than Pillow

        def enc(raw, w, h, out_w):
            import numpy as np
            a = np.frombuffer(raw, np.uint8).reshape(h, w, 4)
            if out_w < w:
                step = max(1, round(w / out_w))
                a = a[::step, ::step]
            return simplejpeg.encode_jpeg(np.ascontiguousarray(a), quality=quality,
                                          colorspace="BGRA", colorsubsampling="420", fastdct=True)
        return enc, "simplejpeg"
    except ImportError:
        from PIL import Image

        def enc(raw, w, h, out_w):
            img = Image.frombuffer("RGB", (w, h), raw, "raw", "BGRX")
            if out_w < w:
                img = img.resize((out_w, round(h * out_w / w)), Image.BILINEAR)
            b = io.BytesIO()
            img.save(b, "JPEG", quality=quality, optimize=False)
            return b.getvalue()
        return enc, "pillow"


class Streamer:
    """One capture thread per client, gated by acks (max 2 frames in flight)."""

    def __init__(self, region, pen, args, loop, send):
        self.region, self.pen, self.args = region, pen, args
        self.loop, self.send = loop, send
        self.inflight = 0
        self.sent_at = []          # send times of frames not yet acked (oldest first)
        self.sent_sizes = []       # their sizes (Wayland hub), for the bytes-in-flight budget
        self.inflight_bytes = 0
        self.ack_sum = self.ack_n = 0.0
        self.cv = threading.Condition()
        self.alive = True
        self.out_w = args.max_width if args.max_width > 0 else min(1600, region[2])
        self.kick = False  # set when pen moves -> capture now
        self.codec = "jpeg"     # "h264" once the client asks for it (Wayland only)
        self.need_key = True    # h264: send nothing until the next keyframe
        if CAPTURE is not None:
            HUB.add(self)      # one shared Wayland capture feeds all clients
        else:
            threading.Thread(target=self.run, daemon=True).start()

    def ack(self):
        with self.cv:
            if self.sent_at:
                self.ack_sum += time.monotonic() - self.sent_at.pop(0)
            if self.sent_sizes:
                self.inflight_bytes = max(0, self.inflight_bytes - self.sent_sizes.pop(0))
                self.ack_n += 1
            self.inflight = max(0, self.inflight - 1)
            self.cv.notify()

    def poke(self):
        with self.cv:
            self.kick = True
            self.cv.notify()

    def stop(self):
        with self.cv:
            self.alive = False
            self.cv.notify()
        if CAPTURE is not None:
            HUB.remove(self)

    def run(self):
        import mss
        MSS = getattr(mss, "MSS", None) or mss.mss
        enc, _ = make_encoder(self.args.quality)
        x, y, w, h = self.region
        mon = {"left": x, "top": y, "width": w, "height": h}
        min_dt = 1.0 / self.args.fps
        last_crc, last_t, last_full = None, 0.0, 0.0
        with MSS() as sct:
            while True:
                with self.cv:
                    while self.alive and self.inflight >= self.args.inflight:
                        self.cv.wait()
                    if not self.alive:
                        return
                    # idle: poll slower unless the pen is active
                    wait = min_dt - (time.monotonic() - last_t)
                    if wait > 0 and not self.kick:
                        self.cv.wait(wait)
                    self.kick = False
                seq = self.pen.last_seq
                t = time.monotonic()
                shot = sct.grab(mon)
                raw = shot.raw
                crc = zlib.crc32(raw)
                last_t = t
                # skip unchanged frames, but refresh once a second
                if crc == last_crc and t - last_full < 1.0:
                    time.sleep(min_dt / 2)
                    continue
                last_crc, last_full = crc, t
                jpg = enc(raw, shot.width, shot.height, min(self.out_w, shot.width))
                with self.cv:
                    self.inflight += 1
                asyncio.run_coroutine_threadsafe(
                    self.send(FRAME_HDR.pack(seq, K_JPEG) + jpg), self.loop)




# server -> client frame header: seq of the last pen packet applied, then what follows
FRAME_HDR = struct.Struct("<IB")
K_JPEG, K_DELTA, K_KEY = 0, 1, 2   # JPEG image, H.264 delta frame, H.264 keyframe (with SPS/PPS)


class WaylandHub:
    """Single capture thread; every frame goes to each client that has room: fewer than
    max_inflight frames on the way, or - for small frames - up to MAX_WINDOW frames as long as
    they add up to at most inflight_bytes. Frames are acked on arrival, so the frame rate is
    capped at window / round-trip time: 2 frames over a 75 ms Wi-Fi round trip is ~27 fps, while
    a 7 KB H.264 frame takes far less than that to send. Counting bytes lets small frames flow
    at full rate, while big ones (JPEG, keyframes) still keep the queue at about 2 frames.
    JPEG quality adapts: drops while clients fall behind, recovers while they keep up."""

    MIN_Q = 40
    MAX_WINDOW = 8

    def __init__(self):
        self.clients = set()
        self.lock = threading.Lock()
        self.started = False
        self.max_inflight = 2
        self.inflight_bytes = 96 * 1024
        self.max_q = 70     # the --quality setting; adaptive quality never goes above it
        self.adaptive = True
        self.jpeg = None    # JpegEncoder, set up with the capture
        self.h264 = None    # H264Encoder, or None if no working encoder is installed

    def add(self, st):
        with self.lock:
            self.clients.add(st)
            if not self.started:
                self.started = True
                threading.Thread(target=self.run, daemon=True).start()

    @staticmethod
    def ack_ms(clients):
        """average ms from sending a frame to the tablet's ack, per client (resets each call)"""
        out = []
        for c in clients:
            with c.cv:
                out.append(f"{c.ack_sum / c.ack_n * 1000:.0f} ms" if c.ack_n else "-")
                c.ack_sum = c.ack_n = 0.0
        return ", ".join(out) or "-"

    def remove(self, st):
        with self.lock:
            self.clients.discard(st)

    def run(self):
        got = sent = skipped = nbytes = 0
        wgot = wskip = 0           # 1-second window for adaptive JPEG quality
        t0 = tw = time.monotonic()
        last_key = 0.0
        enc_s = 0.0                # time spent encoding, for the stats line
        while True:
            now = time.monotonic()
            if self.adaptive and now - tw >= 1.0:
                if wgot >= 5:          # only judge when frames actually flow
                    ratio = wskip / wgot
                    q = self.jpeg.quality
                    if ratio > 0.25:
                        q = max(self.MIN_Q, q - 6)      # behind: smaller frames, quickly
                    elif ratio < 0.05:
                        q = min(self.max_q, q + 2)      # keeping up: sharpen, slowly
                    self.jpeg.set_quality(q)
                wgot = wskip = 0
                tw = now
            if now - t0 >= 5:
                dt = now - t0
                with self.lock:
                    clients = list(self.clients)
                codecs = "+".join(sorted({c.codec for c in clients})) or "-"
                q = f" q{self.jpeg.quality}" if "jpeg" in codecs else ""
                print(f"wayland stream: captured {got / dt:.1f} fps, sent {sent / dt:.1f} fps, "
                      f"skipped {skipped / dt:.1f} fps (client behind), "
                      f"{nbytes / max(sent, 1) / 1024:.0f} KB/frame {CAPTURE.cur_width}px wide {codecs}{q}, "
                      f"{nbytes * 8 / dt / 1e6:.1f} Mbit/s, "
                      f"frame->ack {self.ack_ms(clients)}, encode {enc_s / max(got, 1) * 1000:.1f} ms/frame, "
                      f"width asked {'/'.join(str(c.out_w) for c in clients)} (widest wins)")
                got = sent = skipped = nbytes = 0
                enc_s = 0.0
                t0 = now
            with self.lock:
                clients = list(self.clients)
            if not clients:
                time.sleep(0.05)
                continue
            CAPTURE.set_width(max(c.out_w for c in clients))
            raw = CAPTURE.pull(0.25)  # compositor only sends frames when something changed
            if raw is None:
                continue
            got += 1
            # Encode only for clients with room. A JPEG client that is behind just misses
            # this frame. An H.264 client can't miss one (later frames build on it), so it
            # waits for a fresh keyframe instead; with a single tablet that never happens,
            # because nothing is encoded at all until it has room.
            ready = {"jpeg": [], "h264": []}
            for c in clients:
                with c.cv:
                    if c.alive and (c.inflight < self.max_inflight or (
                            c.inflight < self.MAX_WINDOW and c.inflight_bytes < self.inflight_bytes)):
                        ready[c.codec].append(c)
                    else:
                        skipped += 1
                        if c.codec == "jpeg":
                            wskip += 1
                if c.codec == "jpeg":
                    wgot += 1
            outs = []
            te = time.monotonic()
            if ready["jpeg"]:
                outs += [(ready["jpeg"], data, K_JPEG) for data, _ in self.jpeg.encode(raw)]
            if ready["h264"]:
                for c in clients:
                    if c.codec == "h264" and c not in ready["h264"]:
                        c.need_key = True
                if any(c.need_key for c in ready["h264"]) and now - last_key > 0.3:
                    self.h264.request_keyframe()
                    last_key = now
                outs += [(ready["h264"], data, K_KEY if key else K_DELTA) for data, key in self.h264.encode(raw)]
            enc_s += time.monotonic() - te
            for targets, data, kind in outs:
                for c in targets:
                    if kind != K_JPEG:
                        if kind == K_KEY:
                            c.need_key = False
                        elif c.need_key:
                            continue
                    with c.cv:
                        c.inflight += 1
                        c.inflight_bytes += len(data)
                        c.sent_at.append(time.monotonic())
                        c.sent_sizes.append(len(data))
                    sent += 1
                    nbytes += len(data)
                    asyncio.run_coroutine_threadsafe(
                        c.send(FRAME_HDR.pack(c.pen.last_seq, kind) + data), c.loop)


HUB = WaylandHub()
CAPTURE = None  # WaylandCapture instance when running on Wayland


# ---------------------------------------------------------------- web
def detect_geometry_wayland(args):
    global CAPTURE
    try:
        from wayland_capture import WaylandCapture, JpegEncoder, probe_h264
    except Exception as ex:
        sys.exit(f"Wayland capture needs GStreamer + PyGObject ({ex}).\n"
                 "  sudo apt install python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 "
                 "gstreamer1.0-pipewire gstreamer1.0-plugins-good\n"
                 "  and make the venv see them: "
                 "sed -i 's/include-system-site-packages = false/include-system-site-packages = true/' venv/pyvenv.cfg")
    CAPTURE = WaylandCapture(width=args.max_width or 1600, choose=args.choose_screen)
    HUB.jpeg = JpegEncoder(args.quality)
    if args.encoder != "jpeg":
        HUB.h264, tried = probe_h264(None if args.encoder == "auto" else args.encoder, args.bitrate)
        if HUB.h264:
            print(f"video encoder: {HUB.h264.element} at {args.bitrate} kbit/s")
        else:
            print("video encoder: none working, streaming JPEG"
                  + (f" ({'; '.join(tried)})" if tried else "")
                  + ". For H.264 install gstreamer1.0-plugins-bad + mesa-va-drivers (AMD/Intel GPU) "
                    "or gstreamer1.0-plugins-ugly (x264, software).")
    region = (CAPTURE.x, CAPTURE.y, CAPTURE.w, CAPTURE.h)
    mons = []
    try:  # XWayland knows the monitor layout
        import mss
        MSS = getattr(mss, "MSS", None) or mss.mss
        with MSS() as s:
            mons = [(m["left"], m["top"], m["width"], m["height"]) for m in s.monitors]
    except Exception:
        pass
    # The portal reports compositor (logical) coordinates; XWayland's monitor list can be
    # scaled by a uniform factor f (e.g. KDE with "apps scale themselves"). Find f by matching
    # the shared screen against XWayland's monitors, then keep everything in logical units,
    # which is the space the compositor maps the virtual tablet onto.
    info, f, matches = [], None, []
    for m in mons[1:]:
        k = m[2] / CAPTURE.w
        if abs(m[3] - CAPTURE.h * k) > 2:
            continue
        if CAPTURE.has_pos and (abs(m[0] - CAPTURE.x * k) > 2 or abs(m[1] - CAPTURE.y * k) > 2):
            continue
        matches.append((k, m))
    if matches and len({round(k, 3) for k, _ in matches}) == 1:
        f = matches[0][0]
    to_logical = (lambda r: tuple(round(v / f) for v in r)) if f else (lambda r: r)
    if f and abs(f - 1) > 0.01:
        info.append(f"XWayland scale x{f:g}")
    if args.region:  # explicit pen-mapping area wins (in the monitor-list coordinates printed below)
        region = to_logical(tuple(int(v) for v in args.region.split(",")))
        info.append("pen mapped to --region")
    elif not CAPTURE.has_pos:
        if len(matches) == 1:
            region = to_logical(matches[0][1])
            info.append("position guessed from monitor size")
        else:
            info.append("WARNING: portal gave no screen position and it can't be guessed; "
                        "pen may land on the wrong monitor. Pass --region x,y,w,h "
                        "(see monitor list below).")
    if args.desktop:
        w, h = (int(v) for v in args.desktop.split("x"))
        desktop = (0, 0, w, h)
    else:
        desktop = to_logical(mons[0]) if mons and f else None
        if not desktop or desktop[2] < region[0] + region[2] or desktop[3] < region[1] + region[3]:
            desktop = (0, 0, region[0] + region[2], region[1] + region[3])
    lines = [f"shared screen: {CAPTURE.w}x{CAPTURE.h}, pen area {region[2]}x{region[3]}+{region[0]}+{region[1]}"
             + (f" ({', '.join(info)})" if info else "")]
    lines += [f"{i}: {m[2]}x{m[3]}+{m[0]}+{m[1]}" for i, m in enumerate(mons)]
    return desktop, region, True, lines


def detect_geometry(args):
    if os.environ.get("XDG_SESSION_TYPE") == "wayland" and not args.no_stream and not args.x11:
        return detect_geometry_wayland(args)
    try:
        import mss
        MSS = getattr(mss, "MSS", None) or mss.mss
        with MSS() as s:
            mons = s.monitors
            d = mons[0]
            desktop = (d["left"], d["top"], d["width"], d["height"])
            if args.region:
                region = tuple(int(v) for v in args.region.split(","))
            else:
                m = mons[min(args.monitor, len(mons) - 1)]
                region = (m["left"], m["top"], m["width"], m["height"])
            return desktop, region, True, [
                f"{i}: {m['width']}x{m['height']}+{m['left']}+{m['top']}" for i, m in enumerate(mons)]
    except Exception as ex:  # Wayland or no X
        if not args.desktop:
            sys.exit(f"Screen capture unavailable ({ex}). Use --no-stream --desktop WxH.")
        w, h = (int(v) for v in args.desktop.split("x"))
        region = tuple(int(v) for v in args.region.split(",")) if args.region else (0, 0, w, h)
        return (0, 0, w, h), region, False, []


def route_metrics():
    """interface -> lowest metric of its routes in the main table (/proc/net/route). VPNs like
    NordVPN and wg-quick route through their own table, so the main table still ranks the
    physical links the way the kernel picks them for LAN traffic."""
    best = {}
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            f = line.split()
            if len(f) > 6:
                best[f[0]] = min(best.get(f[0], 1 << 31), int(f[6]))
    except (OSError, ValueError):
        pass
    return best


def lan_ips():
    """IPv4 addresses of the physical interfaces, in the order the kernel prefers them (lowest
    route metric first, so a PC on both Ethernet and Wi-Fi offers the Ethernet address: the
    tablet's packets then come in on the same link the replies leave on). VPN tunnels (tun,
    wg, ppp, tailscale...), docker and VM bridges have no /sys/class/net/*/device, so they are
    skipped, and the address stays the same with a VPN connected. Falls back to the
    default-route address when no physical interface has one."""
    import fcntl
    found, metric = [], route_metrics()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _, name in socket.if_nameindex():
            sys_dir = Path("/sys/class/net") / name
            if not (sys_dir / "device").exists():
                continue
            try:
                if (sys_dir / "operstate").read_text().strip() == "down":
                    continue
                req = struct.pack("256s", name[:15].encode())
                ip = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, req)[20:24])  # SIOCGIFADDR
            except OSError:
                continue
            found.append((metric.get(name, 1 << 31), name, ip))
        if not found:
            s.connect(("10.255.255.255", 1))
            found.append((0, "", s.getsockname()[0]))
    except OSError:
        pass
    finally:
        s.close()
    ips = [ip for *_, ip in sorted(found)]
    return list(dict.fromkeys(ips)) or ["<your-ip>"]


CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
TLS_DIR = CONFIG_HOME / "penguink" / "tls"


def migrate_config():
    """penguink was called penbridge: keep its settings, TLS CA and screen choice"""
    old, new = CONFIG_HOME / "penbridge", CONFIG_HOME / "penguink"
    if old.is_dir() and not new.exists():
        try:
            old.rename(new)
            print(f"moved settings {old} -> {new}")
        except OSError:
            pass


def ensure_tls(ips):
    """HTTPS with a local CA, because browsers only offer WebCodecs (H.264 decoding) on secure
    pages (https or localhost). The CA is made once and trusted on the tablet once; the server
    certificate is reissued by it whenever this PC's addresses change, with nothing to re-trust."""
    import ssl
    import subprocess
    import tempfile
    TLS_DIR.mkdir(parents=True, exist_ok=True)
    ca_key, ca_crt = TLS_DIR / "ca.key", TLS_DIR / "ca.crt"
    key, crt, san_file = TLS_DIR / "server.key", TLS_DIR / "server.crt", TLS_DIR / "server.san"

    def openssl(*cmd):
        r = subprocess.run(["openssl", *cmd], capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"openssl {cmd[0]} failed: {r.stderr.strip()}")
    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    host = socket.gethostname()
    if not (ca_key.exists() and ca_crt.exists()):
        openssl("req", "-x509", *ec, "-keyout", str(ca_key), "-out", str(ca_crt), "-days", "3650",
                "-subj", f"/CN=Penguink local CA ({host})",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        ca_key.chmod(0o600)
        crt.unlink(missing_ok=True)
    san = ",".join(["DNS:localhost", f"DNS:{host}", f"DNS:{host}.local", "IP:127.0.0.1"]
                   + [f"IP:{ip}" for ip in ips if ip[:1].isdigit()])
    stale = not crt.exists() or time.time() - crt.stat().st_mtime > 800 * 86400  # Apple: max 825 days
    if stale or not san_file.exists() or san_file.read_text() != san:
        with tempfile.TemporaryDirectory() as tmp:
            csr, ext = Path(tmp) / "server.csr", Path(tmp) / "ext.cnf"
            ext.write_text(f"subjectAltName={san}\nextendedKeyUsage=serverAuth\n"
                           "basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\n")
            openssl("req", *ec, "-keyout", str(key), "-out", str(csr), "-subj", "/CN=Penguink")
            openssl("x509", "-req", "-in", str(csr), "-CA", str(ca_crt), "-CAkey", str(ca_key),
                    "-set_serial", str(int.from_bytes(os.urandom(8), "big")), "-days", "825",
                    "-extfile", str(ext), "-out", str(crt))
        key.chmod(0o600)
        san_file.write_text(san)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(str(crt), str(key))
    return ctx, ca_crt


def main():
    migrate_config()
    ap = argparse.ArgumentParser(description="Tablet/phone pen -> Linux drawing tablet")
    ap.add_argument("--version", action="version", version=f"Penguink {__version__}")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--monitor", type=int, default=1, help="mss monitor index (0 = all monitors)")
    ap.add_argument("--region", help="x,y,w,h desktop region to map/stream instead of a monitor")
    ap.add_argument("--desktop", help="WxH full desktop size (only needed without screen capture)")
    ap.add_argument("--no-stream", action="store_true", help="input only, no screen mirroring")
    ap.add_argument("--x11", action="store_true", help="force X11 capture even in a Wayland session")
    ap.add_argument("--map", choices=("auto", "screen", "desktop"), default="auto",
                    help="pen mapping: screen = the compositor maps the device to the shared monitor (Wayland), "
                         "desktop = the device spans all monitors (X11); auto picks by session type")
    ap.add_argument("--choose-screen", action="store_true", help="Wayland: ask again which screen to share")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--quality", type=int, default=70, help="JPEG quality 30-95")
    ap.add_argument("--max-width", type=int, default=0, help="max streamed frame width (0 = native; smaller = faster)")
    ap.add_argument("--keyboard-layout", help="desktop keyboard layout, e.g. us, de, si (default: detected)")
    ap.add_argument("--inflight", type=int, default=2,
                    help="frames allowed on the way to the tablet (2 = lowest latency, 3 = more fps on slow Wi-Fi)")
    ap.add_argument("--encoder", default="auto",
                    help="Wayland: H.264 encoder element (auto, vah264enc, nvh264enc, x264enc, ...) or 'jpeg' for JPEG only")
    ap.add_argument("--https", action="store_true", help=argparse.SUPPRESS)   # old flag: HTTPS is always on now
    ap.add_argument("--no-https", action="store_true",
                    help="plain HTTP only (no local certificate; tablets over Wi-Fi then get JPEG instead of H.264)")
    ap.add_argument("--bitrate", type=int, default=10000, help="H.264 bitrate in kbit/s")
    ap.add_argument("--inflight-kb", type=int, default=96,
                    help="Wayland: beyond --inflight, let more small frames (up to 8) be on the way while "
                         "they total at most this many KB (0 = count frames only)")
    ap.add_argument("--fixed-quality", action="store_true",
                    help="Wayland: keep JPEG quality at --quality instead of lowering it when the tablet falls behind")
    args = ap.parse_args()
    args.inflight = max(1, args.inflight)
    HUB.max_inflight, HUB.max_q, HUB.adaptive = args.inflight, args.quality, not args.fixed_quality
    HUB.inflight_bytes = max(0, args.inflight_kb) * 1024

    print("Penguink starting...")
    desktop, region, can_capture, mons = detect_geometry(args)
    stream = can_capture and not args.no_stream
    pen = VirtualPen(desktop, region)
    # Wayland compositors map the virtual tablet onto the shared monitor themselves; on X11 it spans
    # the whole desktop and to_abs places the region inside it
    pen.map_screen = args.map == "screen" or (args.map == "auto" and os.environ.get("XDG_SESSION_TYPE") == "wayland")
    print(f"pen mapping: {'this screen only' if pen.map_screen else 'all monitors'}")
    layout = args.keyboard_layout or detect_layout()
    fingers = Fingers(pen, layout)
    print(f"keyboard layout: {layout} -> undo is Ctrl+{'Y-key' if fingers.key_z == e.KEY_Y else 'Z-key'} "
          f"(override with --keyboard-layout)")

    async def index(_):
        return web.FileResponse(HERE / "static" / "index.html")

    async def ws_handler(request):
        ws = web.WebSocketResponse(max_msg_size=0, compress=False, heartbeat=10)
        await ws.prepare(request)
        sock = request.transport.get_extra_info("socket")
        if sock:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        loop = asyncio.get_running_loop()

        send_lock = asyncio.Lock()  # frames come from a capture thread; never send two at once

        async def send(b):
            async with send_lock:
                if ws.closed:
                    return
                try:
                    await ws.send_bytes(b)
                except (ConnectionError, RuntimeError, asyncio.InvalidStateError):
                    pass  # client went away mid-frame; the handler's cleanup takes care of it

        await ws.send_str(json.dumps({"t": "hello", "w": region[2], "h": region[3], "stream": stream,
                                      "h264": bool(stream and HUB.h264), "kbps": args.bitrate,
                                      "tls": bool(ssl_ctx), "keys": sorted(fingers.keymap)}))
        st = None
        codec = "jpeg"

        def new_streamer():
            s = Streamer(region, pen, args, loop, send)
            s.codec = codec
            return s
        print(f"client connected: {request.remote}")
        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    d = msg.data
                    k = d[0]
                    if k == 1:  # pen packets, possibly batched
                        for i in range(0, len(d) - PEN_PKT.size + 1, PEN_PKT.size):
                            pen.handle(d[i:i + PEN_PKT.size])
                        if st:
                            st.poke()
                    elif k == 2 and st:
                        st.ack()
                elif msg.type == WSMsgType.TEXT:
                    m = json.loads(msg.data)
                    if m.get("t") == "ping":
                        await ws.send_str(json.dumps({"t": "pong", "ts": m["ts"]}))
                    elif m.get("t") == "g":
                        fingers.gesture(m)
                    elif m.get("t") == "touch":
                        fingers.raw(m)
                    elif m.get("t") == "fingers":
                        fingers.preset = PRESETS.get(m.get("app"), PRESETS["blender"])
                        fingers.speed = float(m.get("speed", 1))
                    elif m.get("t") == "view" and stream:
                        if st is None:
                            st = new_streamer()
                        st.out_w = max(320, min(region[2] if args.max_width <= 0 else args.max_width, int(m["w"])))
                    elif m.get("t") == "codec":
                        codec = "h264" if m.get("c") == "h264" and stream and HUB.h264 else "jpeg"
                        print(f"stream codec: {codec}")
                        if st:
                            st.codec, st.need_key = codec, True
                    elif m.get("t") == "keyframe" and st:
                        st.need_key = True   # tablet's decoder failed: resend from a keyframe
                    elif m.get("t") == "quality" and HUB.h264:
                        HUB.h264.set_bitrate(max(500, min(100000, int(m.get("kbps", args.bitrate)))))
                        print(f"video bitrate: {HUB.h264.new_bitrate} kbit/s")
                    elif m.get("t") == "btn":
                        m["id"] = f"{id(ws)}/{m.get('id')}"   # button ids are per tablet
                        fingers.button(m)
                    elif m.get("t") == "stream" and stream:
                        if m["on"] and st is None:
                            st = new_streamer()
                        elif not m["on"] and st:
                            st.stop()
                            st = None
        finally:
            if st:
                st.stop()
            pen.release()
            fingers.release_all()
            print("client disconnected")
        return ws

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)

    async def manifest(_):
        return web.json_response({
            "name": "Penguink", "short_name": "Penguink", "start_url": "/", "scope": "/",
            "display": "fullscreen", "display_override": ["fullscreen", "standalone"],
            "orientation": "any", "background_color": "#111111", "theme_color": "#111111",
            "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                      {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
        }, content_type="application/manifest+json")

    app.router.add_get("/manifest.json", manifest)
    # iOS ignores SVG home-screen icons and also probes /apple-touch-icon*.png on its own
    for route, fname in (("/icon.svg", "icon.svg"), ("/icon-192.png", "icon-192.png"),
                         ("/icon-512.png", "icon-512.png"), ("/apple-touch-icon.png", "apple-touch-icon.png"),
                         ("/apple-touch-icon-precomposed.png", "apple-touch-icon.png")):
        async def static_file(_, f=fname):
            return web.FileResponse(HERE / "static" / f)
        app.router.add_get(route, static_file)

    # HTTP and HTTPS share the port (serve() tells them apart by the first byte). The QR code is
    # plain http, which works at once; the page upgrades itself to https (H.264 video) as soon as
    # the tablet trusts the local CA, which it checks with /probe.
    ssl_ctx = None
    if not args.no_https:
        try:
            ssl_ctx, ca_crt = ensure_tls(lan_ips())
        except (OSError, SystemExit) as ex:
            print(f"HTTPS off ({ex or 'openssl failed'}): tablets over Wi-Fi get JPEG")
    if ssl_ctx:
        async def ca(_):   # the tablet downloads and trusts this once
            return web.FileResponse(ca_crt, headers={
                "Content-Type": "application/x-x509-ca-cert",
                "Content-Disposition": 'attachment; filename="penguink-ca.crt"'})
        app.router.add_get("/ca.crt", ca)

    async def probe(_):   # loads over https only once the tablet trusts the certificate
        return web.Response(status=204, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
    app.router.add_get("/probe", probe)

    print(f"desktop {desktop[2]}x{desktop[3]}+{desktop[0]}+{desktop[1]}")
    print(f"Penguink: region {region[2]}x{region[3]}+{region[0]}+{region[1]}, "
          f"streaming={'on' if stream else 'off'}, encoder={(('wayland/pipewire ' + (HUB.h264.element + '+jpeg' if HUB.h264 else 'jpeg')) if CAPTURE else make_encoder(70)[1]) if stream else '-'}")
    if mons:
        print("monitors: " + " | ".join(mons))
    for ip in lan_ips():
        print(f"  Wi-Fi:  http://{ip}:{args.port}")
    print(f"  USB (Android): adb reverse tcp:{args.port} tcp:{args.port}  ->  http://localhost:{args.port}")
    if ssl_ctx and CAPTURE and HUB.h264:
        print("  smooth video over Wi-Fi: the tablet page offers a one-time certificate setup, then switches to https by itself")
    try:
        asyncio.run(serve(app, args.port, ssl_ctx))
    except KeyboardInterrupt:
        pass


async def serve(app, port, ssl_ctx):
    """HTTP and HTTPS on one port: a TLS connection starts with a handshake record (0x16), plain
    HTTP with a method name, so each accepted socket is peeked at and handed to aiohttp with or
    without TLS. Old https:// bookmarks and home-screen icons keep working next to the http QR code."""
    import signal
    import ssl
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    lsock = socket.create_server(("0.0.0.0", port), backlog=128)
    lsock.setblocking(False)
    pending = set()

    async def hand_over(sock):
        try:
            ready = loop.create_future()
            loop.add_reader(sock.fileno(), lambda: ready.done() or ready.set_result(None))
            try:
                await asyncio.wait_for(ready, 30)
            finally:
                loop.remove_reader(sock.fileno())
            first = sock.recv(1, socket.MSG_PEEK)
            if not first:
                sock.close()
                return
            tls = ssl_ctx if ssl_ctx and first == b"\x16" else None
            await loop.connect_accepted_socket(runner.server, sock, ssl=tls,
                                               ssl_handshake_timeout=15 if tls else None)
        except (OSError, asyncio.TimeoutError, ssl.SSLError):
            sock.close()   # e.g. a tablet that doesn't trust the certificate yet

    async def accept():
        while True:
            sock, _ = await loop.sock_accept(lsock)
            t = asyncio.ensure_future(hand_over(sock))
            pending.add(t)
            t.add_done_callback(pending.discard)

    acceptor = asyncio.ensure_future(accept())
    try:
        await stop.wait()
    finally:
        acceptor.cancel()
        lsock.close()
        await runner.cleanup()


if __name__ == "__main__":
    main()
