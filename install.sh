#!/usr/bin/env bash
# Penguink installer: sets everything up and adds an app icon to your menu.
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/.local/share/penguink"
BIN="$HOME/.local/bin"
mkdir -p "$APP" "$BIN" "$HOME/.local/share/applications" "$HOME/.local/share/icons/hicolor/scalable/apps"

echo "==> Copying files"
cp -r "$SRC/server.py" "$SRC/wayland_capture.py" "$SRC/static" "$APP/"

echo "==> System packages (asks for your password)"
if command -v apt-get >/dev/null; then
  sudo apt-get install -y python3-venv python3-pip python3-gi gir1.2-gstreamer-1.0 \
    gir1.2-gst-plugins-base-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-good gstreamer1.0-plugins-base
  # H.264 video encoders (VA-API/NVENC, x264); Penguink falls back to JPEG without them
  sudo apt-get install -y gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly mesa-va-drivers || true
fi

echo "==> Creating Python environment"
rm -rf "$APP/venv"
python3 -m venv --system-site-packages "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q aiohttp evdev mss pillow
"$APP/venv/bin/pip" install -q simplejpeg numpy || echo "   (simplejpeg skipped - fine)"

echo "==> Allowing the virtual pen device (asks for your password once)"
echo 'KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"' | \
  sudo tee /etc/udev/rules.d/99-uinput.rules >/dev/null
echo uinput | sudo tee /etc/modules-load.d/uinput.conf >/dev/null
sudo modprobe uinput
sudo udevadm control --reload && sudo udevadm trigger
NEED_RELOGIN=0
if ! id -nG "$USER" | grep -qw input; then sudo usermod -aG input "$USER"; NEED_RELOGIN=1; fi

echo "==> Installing launcher"
cat > "$BIN/penguink" <<EOF
#!/usr/bin/env bash
# Click once = start, click again = stop.
PIDF="\${XDG_RUNTIME_DIR:-/tmp}/penguink.pid"
LOG="\${XDG_RUNTIME_DIR:-/tmp}/penguink.log"
note(){ command -v notify-send >/dev/null && notify-send -i penguink "Penguink" "\$1" || echo "\$1"; }
if [ -f "\$PIDF" ] && kill -0 "\$(cat "\$PIDF")" 2>/dev/null; then
  kill "\$(cat "\$PIDF")"; rm -f "\$PIDF"; note "Stopped"; exit 0
fi
ARGS="\$(cat "$APP/args" 2>/dev/null)"
"$APP/venv/bin/python" "$APP/server.py" \$ARGS "\$@" >"\$LOG" 2>&1 &
echo \$! > "\$PIDF"
sleep 1.2
if ! kill -0 "\$(cat "\$PIDF")" 2>/dev/null; then note "Failed to start: \$(tail -n 2 "\$LOG")"; rm -f "\$PIDF"; exit 1; fi
IP=\$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if(\$i=="src") print \$(i+1)}')
command -v adb >/dev/null && adb reverse tcp:8765 tcp:8765 >/dev/null 2>&1 && USB=" | USB: localhost:8765"
note "Running - open on tablet:  http://\$IP:8765\$USB   (click icon again to stop)"
EOF
chmod +x "$BIN/penguink"

cp "$SRC/static/icon.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/penguink.svg"

cat > "$HOME/.local/share/applications/penguink.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Penguink
Comment=Use tablet or phone as a drawing tablet (click again to stop)
Exec=$BIN/penguink
Icon=penguink
Terminal=false
Categories=Graphics;Utility;
EOF
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
gtk-update-icon-cache "$HOME/.local/share/icons/hicolor" 2>/dev/null || true

echo
echo "Done! Find 'Penguink' in your app menu, right-click -> Add to Favorites / Pin to taskbar."
echo "Optional settings: put flags in $APP/args, e.g.  echo '--monitor 2' > $APP/args"
[ $NEED_RELOGIN = 1 ] && echo "IMPORTANT: log out and back in once (or reboot) before first use."
exit 0
