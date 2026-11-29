#!/usr/bin/env python3
"""Diagnose slow Wayland capture: measures how many frames PipeWire delivers
with different pipeline settings. Keep something moving on the shared screen
(drag a window, play a video) while it runs.

    venv/bin/python capture_test.py [--choose]
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wayland_capture import WaylandCapture, Gst  # noqa: E402

SECS = 6
cap = WaylandCapture(choose="--choose" in sys.argv)  # --choose: always show the screen picker
print(f"portal stream: node {cap.node}, size {cap.w}x{cap.h}, "
      f"position {'given' if cap.has_pos else 'NOT given'} ({cap.x},{cap.y})")
cap.pipe.set_state(Gst.State.NULL)  # stop penguink's own pipeline; we test our own

src = f"pipewiresrc fd={cap.fd} path={cap.node} do-timestamp=true"
TESTS = {
    "C force system memory (no DMA-BUF)":     f"{src} name=src ! video/x-raw ! fakesink sync=false",
    "E system memory + square pixels":        f"{src} name=src ! video/x-raw,pixel-aspect-ratio=1/1 ! fakesink sync=false",
    "F new penguink pipeline":               f"{src} name=src ! video/x-raw,pixel-aspect-ratio=1/1 ! videoscale ! "
                                              f"video/x-raw,width=1600,pixel-aspect-ratio=1/1 ! videoconvert ! "
                                              f"video/x-raw,format=I420 ! jpegenc quality=70 ! fakesink sync=false",
}

for name, desc in TESTS.items():
    try:
        pipe = Gst.parse_launch(desc)
    except Exception as ex:
        print(f"{name:40} could not build: {ex}")
        continue
    n = [0]
    pad = pipe.get_by_name("src").get_static_pad("src")
    pad.add_probe(Gst.PadProbeType.BUFFER, lambda *_: (n.__setitem__(0, n[0] + 1), Gst.PadProbeReturn.OK)[1])
    pipe.set_state(Gst.State.PLAYING)
    time.sleep(1)               # let it negotiate
    n[0] = 0
    time.sleep(SECS)
    got = n[0]
    caps = pad.get_current_caps()
    err = pipe.get_bus().pop_filtered(Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    print(f"{name:40} {got / SECS:5.1f} fps   caps: {caps.to_string() if caps else '-'}"
          + (f"   ERROR: {err.parse_error()[0].message}" if err else ""))


# ---- the server's own code path: WaylandCapture.pull() into an appsink, like the server
def pull_for(label, secs=SECS):
    n, t0 = 0, time.monotonic()
    while time.monotonic() - t0 < secs:
        if cap.pull(0.25) is not None:
            n += 1
    pad = cap.pipe.get_by_name("cf").get_static_pad("src")
    caps = pad.get_current_caps()
    print(f"{label:40} {n / secs:5.1f} fps   out caps: {caps.to_string() if caps else '-'}")

cap._start_pipeline(1600)
time.sleep(1)
pull_for("G server pipeline, fixed size")
cap.set_width(1200)   # what happens when the tablet asks for another size
pull_for("H server pipeline, after size change")
cap.pipe.set_state(Gst.State.NULL)
