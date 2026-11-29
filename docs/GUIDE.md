# Penguink guide

Everything beyond the basics: how it works, options, setup without the package, Wayland video and releasing. Back to the [README](../README.md).

## Why it lags less than Weylus
- **Pen input goes straight into the kernel.** The PC gets a virtual pen tablet through `uinput`, with pressure, tilt, eraser and barrel button. Every app sees it as a real tablet: Krita, GIMP, Xournal++, Inkscape, MyPaint. It works on X11 and Wayland.
- **Input is batched, tiny and sent with no delay.** Each pen sample is 14 bytes. Samples are sent over a WebSocket with `TCP_NODELAY` and use `pointerrawupdate` and coalesced events where the browser supports them.
- **The screen can never fall behind.** At most 2 frames are in flight at once. If Wi-Fi hiccups, frames get dropped rather than queued up, so you always see the newest screen and never one from a second ago. Unchanged frames aren't sent at all.
- **H.264 video on Wayland.** When an H.264 encoder is installed and the tablet's browser can decode video (WebCodecs), the screen is streamed as low-latency H.264 (no B-frames, hardware-encoded on VA-API or NVENC where available) instead of a full JPEG per frame. That's a fraction of the data, so 60 fps is realistic even while panning. A frame is only encoded when the tablet has room for it. JPEG remains the fallback, and the Settings (the sliders icon at the top right) can switch to it.
- **Instant ink preview.** A blue line is drawn under the pen the moment you touch the screen. It disappears once a real frame that includes those pen events arrives, so strokes feel immediate even when the stream is slow.

## Install
**Ubuntu 24.04+ / Debian 12+ / Mint / Pop!_OS:** download `penguink_<version>_all.deb` from the
[latest release](https://github.com/AlesJelovcan/Penguink/releases/latest), then
```bash
sudo apt install ./penguink_*_all.deb          # pulls in all dependencies
```

**From source:** `packaging/build-deb.sh` builds `dist/penguink_<version>_all.deb`.

Then start **Penguink** from the app menu. A tray icon appears next to the clock: a one-colour penguin that matches your panel, solid while the server runs and faded when it's stopped. Its menu shows the tablet address, connected tablets and fps, and has Start/Stop, *choose screen*, *Show log* and *Start at login*. Middle-click toggles the server on and off. **Connect a tablet (QR code)…** shows a big QR code of the address: point the tablet's camera at it. Opening Penguink from the app menu or a pinned icon while it's already running opens this window. You can also run `penguink -f` in a terminal to see the log. Flags you always want go in `~/.config/penguink/args`, e.g. `echo '--monitor 1' > ~/.config/penguink/args`. The package sets up `/dev/uinput` access itself, so there's no group change or re-login.

## Setup by hand (once)
```bash
pip install aiohttp evdev mss pillow
pip install simplejpeg numpy        # optional, ~2-3x faster JPEG encoding

# allow your user to create the virtual pen
echo 'KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"' | \
  sudo tee /etc/udev/rules.d/99-uinput.rules
sudo usermod -aG input $USER
sudo modprobe uinput && sudo udevadm control --reload && sudo udevadm trigger
# then log out and back in
```

## Run
```bash
python3 server.py --monitor 1        # it prints the monitor list and the URL
```
Then open the printed `http://<pc-ip>:8765` page on the tablet. On the iPad, use Share → **Add to Home Screen** so it runs fullscreen.

### USB (Android, lowest latency)
```bash
adb reverse tcp:8765 tcp:8765
```
Then open `http://localhost:8765` in Chrome on the phone or tablet.

### iPad
Use Wi-Fi. Put the PC on Ethernet or 5 GHz and the iPad on 5 GHz. Also turn off **Settings → Apple Pencil → Scribble**, because it eats pen strokes.

## Options
| flag | meaning |
|---|---|
| `--monitor N` | which monitor to map and stream (0 = all monitors) |
| `--region x,y,w,h` | map a custom area, e.g. just the Krita canvas. Smaller area = sharper picture and higher fps |
| `--max-width 1280` / `--quality 70` / `--fps 60` | trade picture sharpness for speed (default width: native) |
| `--map screen\|desktop` | where the pen lands. Default `auto`: on Wayland the desktop maps the tablet onto the shared screen (`screen`); on X11 it spans all monitors and Penguink aims at the right one (`desktop`). Only override if the pen lands in the wrong place |
| `--no-stream` | input only, like a Wacom tablet without a screen. Lowest possible latency |
| `--choose-screen` | Wayland: show the screen picker again instead of reusing the saved choice |
| `--inflight 3` | allow 3 frames on the way to the tablet instead of 2: more fps on slow Wi-Fi, slightly older picture |
| `--inflight-kb 96` | Wayland: also let up to 8 small frames be on the way while they total at most this many KB. This is what lets H.264 reach 60 fps when Wi-Fi round trips are long. `0` turns it off |
| `--fixed-quality` | Wayland: don't lower JPEG quality automatically when the tablet falls behind |

In Settings on the tablet (the sliders icon at the top right) you can turn the ink preview, the screen mirror, finger drawing and the pressure curve on or off, and change the stream resolution. *Smoothing* evens out small jitter in slow lines. It uses a one-euro filter, which smooths less the faster the pen moves, so quick strokes don't lag. The default is light, and 0 turns it off.

## Fingers
Pick a mode in Settings:
- **Pan / zoom (mouse emulation):** two fingers drag to pan and pinch to zoom. Penguink turns these into the mouse and keyboard moves the chosen app understands:
  - **Blender:** Shift+middle-drag pans, the scroll wheel zooms. Works with Grease Pencil.
  - **Krita:** middle-drag pans, the scroll wheel zooms.
  - **GIMP / Inkscape:** middle-drag pans, Ctrl+wheel zooms.
  - **Other:** scrolls the window, Ctrl+wheel zooms.
- **Native touch:** passes the fingers through as a real multitouch screen, for apps that support pinch themselves. Experimental: your desktop decides which monitor the touches land on.
- **Draw like the pen:** for devices without a pen.
- **Ignore**

Any finger that touches down within half a second of the pen is treated as a palm and ignored. A two-finger tap sends Ctrl+Z (undo) and a three-finger tap sends Ctrl+Shift+Z (redo).

**Zoom / move the whole screen view:** pinch and drag move the mirrored desktop itself, like a photo. Zoom out to see the whole screen as a small square, or zoom in to work on details. The pen always lands under the tip. When zoomed in, Penguink streams at full resolution so the picture stays as sharp as possible. The **App/View** button on the top bar switches fingers between the two modes, and the round-arrow button (shown while the view is moved) resets it.

**Pen side button** (Settings → Pen → *Side button*), for pens that have one, such as the Galaxy S Pen:
- **Pen button** (default): the PC sees the pen's own button, so you choose its action in the app (Krita: Settings → Configure Krita → Canvas Input Settings) or in your desktop's tablet settings.
- **Eraser:** the pen erases while it's active.
- **Shortcut:** any key or combination, e.g. `ctrl` for Krita's colour picker, or `shift` for a tool's alternate mode.

*Eraser* and *Shortcut* can be **Hold** (active while you press the button) or **Toggle** (each press switches it on or off, and a short message shows which). On a Samsung, turn off **Air command** (Settings → Advanced features → S Pen) if pressing the button opens a menu. ⚙ → *Show input debug* shows `buttons=2` while the browser sees the button.

**Programmable buttons:** the grid button on the top bar shows a bar of keyboard buttons. Drag its handle to any screen edge: on the left or right it stands up, at the top or bottom it lies down. Size and number of rows/columns are in Settings → Buttons. Each button sends a key or a combination (`ctrl+shift+z`, `space`, `alt`, `f5`, `num1`, ...) in one of three modes:
- **Tap:** press and release, e.g. undo.
- **Hold:** the keys stay down while your finger stays on the button, e.g. hold Space to pan in Krita while the pen drags, or hold Ctrl to pick a colour.
- **Toggle:** one tap presses, the next releases.
- **Next stroke:** tap it, and the keys stay down through your next pen stroke and release when the pen lifts. Nothing has to stay on the screen while you draw. Use this on an iPad, where Safari ignores the Pencil while a finger rests on the screen, so *Hold* doesn't work there. On iPad, every default button except Undo and Redo uses this mode, and so do new buttons.

Tap **✎** to edit: tap a button to change its label, keys or mode, or to move or delete it. **+** adds a button, **⊞** sets the number of columns (1 gives a vertical strip, 8 a horizontal bar), **↺** restores the defaults and **✓** finishes. Buttons work while you draw and are never palm-rejected. Disconnecting releases every held key.

**Stream quality** (Settings): *Video bitrate* sets how many Mbit/s the H.264 stream may use. Higher is sharper, especially while panning, but needs better Wi-Fi. *Stream resolution* sets the size of the stream relative to the tablet's screen, and the actual size is shown next to it and on the top bar. The server log line `wayland stream: ...` shows captured vs sent fps and encode time per frame: if *captured* is below 60, the PC side is the limit, not the Wi-Fi.

Blender: for zoom to follow your fingers, turn on Preferences → Navigation → **Zoom to Mouse Position**.

## Wayland
Mirroring works on Wayland through the system screen-sharing portal, the same one OBS and browsers use. The first time you start Penguink, a dialog asks which screen to share. Penguink remembers your choice after that. It needs these extra packages:
```bash
sudo apt install python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
     gstreamer1.0-pipewire gstreamer1.0-plugins-good
python3 -m venv --system-site-packages venv   # the venv must see python3-gi
```
For **H.264 video** (much smoother), also install an encoder. GPU encoding through VA-API (AMD/Intel) or NVENC (NVIDIA) comes with `gstreamer1.0-plugins-bad` (plus `mesa-va-drivers` on AMD). Software x264 comes with `gstreamer1.0-plugins-ugly`:
```bash
sudo apt install gstreamer1.0-plugins-bad mesa-va-drivers gstreamer1.0-plugins-ugly
```
At startup the server prints which encoder it picked (`video encoder: ...`). Use `--encoder x264enc` (or any other element name) to force one, `--encoder jpeg` to turn video off, and `--bitrate` (kbit/s, default 10000) to trade sharpness for bandwidth.

Browsers only allow video decoding on secure pages. Over `adb reverse` (`http://localhost`) that already holds. Over Wi-Fi, the QR code opens a plain `http://` page, which works at once with still pictures (JPEG). The same port also serves HTTPS with a local certificate authority that Penguink creates in `~/.config/penguink/tls/`. The tablet page offers **Get smooth video**: it walks you through trusting that certificate once (iPad: download, *Profile Downloaded* → Install, then General → About → **Certificate Trust Settings**; Android: *Install a certificate* → *CA certificate*), notices by itself when it's trusted and switches to `https://`, keeping your settings. After that it switches straight away every time. `--no-https` turns the HTTPS side off.

The status line on the tablet says *smooth video* when H.264 is on and *still pictures* for JPEG.

On Wayland, `--region` changes only where the pen lands, not what gets streamed. The whole shared screen is always streamed. To force the old X11 capture, use `--x11`.

## Releasing
1. Bump `__version__` in `server.py`, commit, then `git tag v<version> && git push --tags`.
   GitHub Actions (`.github/workflows/release.yml`) builds the `.deb`, test-installs it and attaches it to a new release.

## License
MIT, see [LICENSE](../LICENSE). The packages bundle [python-mss](https://github.com/BoboTiG/python-mss) (MIT).
