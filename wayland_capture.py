"""
Wayland screen capture for Penguink via xdg-desktop-portal ScreenCast + PipeWire.

The compositor pushes frames only when something changes; GStreamer scales them
to raw NV12, and an appsink with max-buffers=1/drop=true always holds just the
newest frame, so nothing can queue up and add latency. Encoding (JPEG, or H.264
for tablets that can decode video) happens in separate appsrc pipelines, only
for frames a client has room for.

System packages (Ubuntu/Debian):
  sudo apt install python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
       gstreamer1.0-pipewire gstreamer1.0-plugins-good gstreamer1.0-plugins-base
For H.264 also: gstreamer1.0-plugins-bad (VA-API / NVENC encoders, h264parse) and
mesa-va-drivers (AMD) or gstreamer1.0-plugins-ugly (x264, software).
The venv must see system packages (python3 -m venv --system-site-packages venv).
"""
import os
import re
import time
from pathlib import Path

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gio, GLib, Gst  # noqa: E402
try:
    gi.require_version("GstVideo", "1.0")
    from gi.repository import GstVideo  # noqa: E402  (force-key-unit events)
except (ValueError, ImportError):
    GstVideo = None

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SC = "org.freedesktop.portal.ScreenCast"
TOKEN_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "penguink" / "restore_token"


class PortalError(RuntimeError):
    pass


class WaylandCapture:
    def __init__(self, width=1600, choose=False):
        self.choose = choose  # True: ignore the saved choice and show the screen picker
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.n = 0
        self._start_session()
        self._start_pipeline(width)

    # ---------------------------------------------------------- portal
    def _prop(self, name):
        try:
            v = self.bus.call_sync(PORTAL, PORTAL_PATH, "org.freedesktop.DBus.Properties", "Get",
                                   GLib.Variant("(ss)", (SC, name)), GLib.VariantType("(v)"),
                                   Gio.DBusCallFlags.NONE, -1, None)
            return v.unpack()[0]
        except GLib.Error:
            return None

    def _request(self, method, build_params):
        """Call a portal method that answers through a Request.Response signal."""
        self.n += 1
        token = f"penguink{os.getpid()}_{self.n}"
        path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"
        loop = GLib.MainLoop()
        out = {}

        def on_response(_c, _s, _o, _i, _n, params, _u):
            out["code"], out["res"] = params.unpack()
            loop.quit()

        sid = self.bus.signal_subscribe(PORTAL, "org.freedesktop.portal.Request", "Response", path,
                                        None, Gio.DBusSignalFlags.NONE, on_response, None)
        try:
            self.bus.call_sync(PORTAL, PORTAL_PATH, SC, method, build_params(token), None,
                               Gio.DBusCallFlags.NONE, -1, None)
            loop.run()
        finally:
            self.bus.signal_unsubscribe(sid)
        if out["code"] != 0:
            raise PortalError(f"{method}: cancelled or denied (code {out['code']})")
        return out["res"]

    def _start_session(self):
        V = GLib.Variant
        res = self._request("CreateSession", lambda t: V("(a{sv})", ({
            "handle_token": V("s", t), "session_handle_token": V("s", "s" + t)},)))
        self.session = res["session_handle"]

        version = self._prop("version") or 1
        cursor_modes = self._prop("AvailableCursorModes") or 1
        opts = {
            "types": V("u", 1),                     # monitors
            "multiple": V("b", False),
            "cursor_mode": V("u", 2 if cursor_modes & 2 else 1),  # embedded cursor if possible
        }
        if version >= 4:                            # remember the choice -> no prompt next time
            opts["persist_mode"] = V("u", 2)
            if TOKEN_FILE.exists() and not self.choose:
                opts["restore_token"] = V("s", TOKEN_FILE.read_text().strip())

        def sel(t):
            o = dict(opts)
            o["handle_token"] = V("s", t)
            return V("(oa{sv})", (self.session, o))
        self._request("SelectSources", sel)

        print("Wayland: choose the screen to share in the dialog (only needed the first time)...", flush=True)
        res = self._request("Start", lambda t: V("(osa{sv})", (self.session, "", {"handle_token": V("s", t)})))
        streams = res.get("streams") or []
        if not streams:
            raise PortalError("no screen selected")
        if res.get("restore_token"):
            TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(res["restore_token"])
        self.node, props = streams[0]
        self.has_pos = "position" in props   # some portals (e.g. KDE) omit it
        self.x, self.y = props.get("position", (0, 0))
        self.w, self.h = props.get("size", (1920, 1080))

        reply, fds = self.bus.call_with_unix_fd_list_sync(
            PORTAL, PORTAL_PATH, SC, "OpenPipeWireRemote",
            V("(oa{sv})", (self.session, {})), GLib.VariantType("(h)"),
            Gio.DBusCallFlags.NONE, -1, None, None)
        self.fd = fds.get(reply.unpack()[0])

    # ---------------------------------------------------------- gstreamer
    def _caps(self, width):
        width = max(320, min(int(width), int(self.w))) // 2 * 2
        height = max(2, round(self.h * width / self.w)) // 2 * 2
        return f"video/x-raw,width={width},height={height},pixel-aspect-ratio=1/1"

    def _start_pipeline(self, width):
        Gst.init(None)
        self.cur_width = width
        # "video/x-raw" forces plain system memory: DMA-BUF negotiation fails on some
        # setups (KDE: "target not found") and then no frames arrive. The explicit
        # pixel-aspect-ratio stops pipewiresrc's open PAR range fixating to 1/2147483647,
        # which later breaks negotiation. Scale first, then convert: far less work.
        # The pipeline ends in raw NV12 frames (what H.264 encoders take natively, and jpegenc
        # accepts it too); encoding happens in separate pipelines (JpegEncoder / H264Encoder)
        # only when a client has room for a frame.
        desc = (f"pipewiresrc fd={self.fd} path={self.node} do-timestamp=true ! "
                f"video/x-raw,pixel-aspect-ratio=1/1 ! "
                f"videoscale n-threads=4 add-borders=true ! "
                f"capsfilter name=cf caps=\"{self._caps(width)}\" ! "
                f"videoconvert n-threads=4 ! video/x-raw,format=NV12 ! "
                f"appsink name=sink drop=true max-buffers=1 sync=false")
        try:
            self.pipe = Gst.parse_launch(desc)
        except GLib.Error:  # older elements without n-threads
            self.pipe = Gst.parse_launch(desc.replace(" n-threads=4", ""))
        self.sink = self.pipe.get_by_name("sink")
        self.cf = self.pipe.get_by_name("cf")
        self.pipe.set_state(Gst.State.PLAYING)
        self.gbus = self.pipe.get_bus()
        self.built_at = time.monotonic()

    def set_width(self, width):
        """Change the streamed width. Changing caps on a running pipewiresrc pipeline makes
        the compositor (KDE at least) nearly stop sending frames, so rebuild the pipeline
        instead - at most once a second, and only for a real (>15%) change."""
        if self._caps(width) == self._caps(self.cur_width):
            return
        if abs(width - self.cur_width) < 0.15 * self.cur_width or time.monotonic() - self.built_at < 1.0:
            return
        print(f"stream width: {self._caps(self.cur_width)} -> {self._caps(width)}", flush=True)
        self.pipe.set_state(Gst.State.NULL)
        self._start_pipeline(width)

    def pull(self, timeout_s=0.25):
        """Newest raw frame (a Gst.Sample, NV12), or None if nothing changed within timeout."""
        msg = self.gbus.pop_filtered(Gst.MessageType.ERROR)
        if msg:
            err, dbg = msg.parse_error()
            self.errors = getattr(self, "errors", 0) + 1
            if self.errors <= 3 or self.errors % 50 == 0:
                print(f"capture error #{self.errors}: {err.message} ({dbg}) - restarting capture", flush=True)
            self.pipe.set_state(Gst.State.NULL)
            self.pipe.set_state(Gst.State.PLAYING)
        return self.sink.emit("try-pull-sample", int(timeout_s * Gst.SECOND))


# -------------------------------------------------------------- encoders
def _set(el, name, value):
    """Set a property only if this element has it (encoder properties differ per plugin version).
    util_set_object_arg parses strings, so enums can be given by nick."""
    if el.find_property(name) is None:
        return False
    try:
        Gst.util_set_object_arg(el, name, str(value).lower() if isinstance(value, bool) else str(value))
        return True
    except Exception:
        return False


class GstEncoder:
    """appsrc -> <chain> -> appsink. Raw frames go in only when a client can take one, so
    the encoder never works on frames nobody will see. Rebuilt when the frame size changes."""

    def __init__(self):
        Gst.init(None)
        self.pipe = None
        self.size = None
        self.t0 = time.monotonic()

    def _chain(self):
        raise NotImplementedError

    def _configure(self, pipe):
        pass

    def _build(self, w, h):
        if self.pipe:
            self.pipe.set_state(Gst.State.NULL)
        caps = f"video/x-raw,format=NV12,width={w},height={h},framerate=60/1,pixel-aspect-ratio=1/1"
        desc = (f"appsrc name=src is-live=true format=time caps=\"{caps}\" ! {self._chain()} ! "
                f"appsink name=sink sync=false emit-signals=false")
        self.pipe = Gst.parse_launch(desc)
        self._configure(self.pipe)
        self.src = self.pipe.get_by_name("src")
        self.sink = self.pipe.get_by_name("sink")
        self.bus = self.pipe.get_bus()
        if self.pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError(f"{type(self).__name__}: pipeline failed to start")
        self.size = (w, h)

    def encode(self, sample, timeout_s=0.2):
        """Encode one raw sample; returns a list of (bytes, is_keyframe)."""
        s = sample.get_caps().get_structure(0)
        size = (s.get_value("width"), s.get_value("height"))
        if size != self.size:
            self._build(*size)
        msg = self.bus.pop_filtered(Gst.MessageType.ERROR)
        if msg:
            err, dbg = msg.parse_error()
            print(f"encoder error: {err.message} ({dbg}) - rebuilding", flush=True)
            self._build(*size)
        buf = sample.get_buffer().copy()   # shallow copy: shares the pixels, own timestamps
        buf.pts = int((time.monotonic() - self.t0) * Gst.SECOND)
        buf.dts = Gst.CLOCK_TIME_NONE
        buf.duration = Gst.CLOCK_TIME_NONE
        self.src.emit("push-buffer", buf)
        out = []
        smp = self.sink.emit("try-pull-sample", int(timeout_s * Gst.SECOND))
        while smp is not None:
            b = smp.get_buffer()
            out.append((b.extract_dup(0, b.get_size()), not b.has_flags(Gst.BufferFlags.DELTA_UNIT)))
            smp = self.sink.emit("try-pull-sample", 0)   # drain anything else that is ready
        return out

    def close(self):
        if self.pipe:
            self.pipe.set_state(Gst.State.NULL)
            self.pipe = None
            self.size = None


class JpegEncoder(GstEncoder):
    def __init__(self, quality=70):
        super().__init__()
        self.quality = quality

    def _chain(self):
        return f"jpegenc name=enc quality={self.quality}"

    def _configure(self, pipe):
        _set(pipe.get_by_name("enc"), "idct-method", "ifast")

    def set_quality(self, q):
        """JPEG quality can change on the running pipeline - no renegotiation involved."""
        q = int(q)
        if q != self.quality:
            self.quality = q
            if self.pipe:
                self.pipe.get_by_name("enc").set_property("quality", q)


def h264_candidates():
    """H.264 encoder element names to try, best first. VA (AMD/Intel, low power) before NVENC
    (wakes a laptop's discrete GPU), software x264/openh264 last."""
    reg = Gst.Registry.get()
    names = [f.get_name() for f in reg.get_feature_list(Gst.ElementFactory)]
    va = sorted(n for n in names if re.fullmatch(r"va(renderD\d+)?h264(lp)?enc", n))
    va.sort(key=lambda n: ("lp" not in n, n))   # low-power VA variant first where it exists
    order = va + ["vaapih264enc", "nvh264enc", "nvautogpuh264enc", "nvcudah264enc", "qsvh264enc",
                  "x264enc", "openh264enc"]
    seen = []
    for n in order:
        if n in names and n not in seen:
            seen.append(n)
    return seen


class H264Encoder(GstEncoder):
    """Low-latency H.264: no B-frames, no lookahead, constant bitrate, Annex B byte-stream with
    SPS/PPS repeated before every keyframe so a decoder can start at any keyframe."""

    def __init__(self, element, bitrate_kbps=10000):
        super().__init__()
        self.element = element
        self.bitrate = bitrate_kbps
        self.want_key = False
        self.new_bitrate = None   # set from the web thread, applied by the encoding thread
        self.has_parse = Gst.ElementFactory.find("h264parse") is not None

    def _chain(self):
        parse = "h264parse config-interval=-1 ! " if self.has_parse else ""
        return (f"videoconvert ! video/x-raw,format=NV12 ! {self.element} name=enc ! {parse}"
                f"video/x-h264,stream-format=byte-stream,alignment=au")

    def _configure(self, pipe):
        enc, n, kbps = pipe.get_by_name("enc"), self.element, self.bitrate
        if n == "x264enc":
            for k, v in [("tune", "zerolatency"), ("speed-preset", "ultrafast"), ("bitrate", kbps),
                         ("vbv-buf-capacity", 100), ("key-int-max", 600), ("bframes", 0),
                         ("byte-stream", True)]:
                _set(enc, k, v)
        elif n == "openh264enc":
            for k, v in [("bitrate", kbps * 1000), ("complexity", "low"), ("gop-size", 600),
                         ("rate-control", "bitrate"), ("usage-type", "screen")]:
                _set(enc, k, v)
        elif n.startswith("nv"):
            _set(enc, "preset", "p1") or _set(enc, "preset", "low-latency-hp")
            for k, v in [("tune", "ultra-low-latency"), ("zerolatency", True), ("bframes", 0),
                         ("rc-lookahead", 0), ("rc-mode", "cbr"), ("bitrate", kbps),
                         ("gop-size", 600), ("repeat-sequence-header", True)]:
                _set(enc, k, v)
        elif n == "vaapih264enc":
            for k, v in [("rate-control", "cbr"), ("bitrate", kbps), ("max-bframes", 0),
                         ("keyframe-period", 600), ("tune", "low-power")]:
                _set(enc, k, v)
        else:   # va*h264enc, qsvh264enc
            for k, v in [("rate-control", "cbr"), ("bitrate", kbps), ("b-frames", 0),
                         ("key-int-max", 600), ("target-usage", 7)]:
                _set(enc, k, v)

    def request_keyframe(self):
        self.want_key = True

    def set_bitrate(self, kbps):
        self.new_bitrate = int(kbps)

    def encode(self, sample, timeout_s=0.2):
        if self.new_bitrate and self.new_bitrate != self.bitrate:
            # not every encoder takes a new bitrate while running: rebuild (starts with a keyframe)
            self.bitrate, self.new_bitrate = self.new_bitrate, None
            self.close()
        if self.want_key and self.pipe:
            self.want_key = False
            ev = None
            if GstVideo is not None:
                ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
            if ev is None or not self.sink.send_event(ev):
                self.close()   # no force-key-unit support: a fresh encoder starts with a keyframe
        return super().encode(sample, timeout_s)


def probe_h264(preferred=None, bitrate_kbps=10000):
    """Return a working H264Encoder, or None. Each candidate must turn a test frame into a
    keyframe: an element can be installed yet unusable (no GPU access, missing driver)."""
    Gst.init(None)
    names = [preferred] if preferred else h264_candidates()
    w, h = 320, 240
    caps = Gst.Caps.from_string(f"video/x-raw,format=NV12,width={w},height={h},framerate=60/1")
    raw = Gst.Buffer.new_wrapped(bytes([16]) * (w * h) + bytes([128]) * (w * h // 2))
    test = Gst.Sample.new(raw, caps, None, None)
    tried = []
    for n in names:
        if not Gst.ElementFactory.find(n):
            tried.append(f"{n}: not installed")
            continue
        enc = H264Encoder(n, bitrate_kbps)
        try:
            out = []
            for _ in range(5):   # some encoders hold the first frame or two
                out += enc.encode(test, 0.5)
                if out:
                    break
            if out and out[0][1]:
                enc.close()
                return enc, tried
            tried.append(f"{n}: no output")
        except Exception as ex:
            tried.append(f"{n}: {ex}")
        enc.close()
    return None, tried
