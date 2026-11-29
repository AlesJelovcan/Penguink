#!/usr/bin/env python3
"""
Penguink tray: a system-tray icon that runs the Penguink server and shows its state.

    python3 tray.py [server flags]     e.g. --choose-screen, --inflight 3
    python3 tray.py --stop             tell a running tray to stop the server
    python3 tray.py --quit             tell a running tray to quit

Only one tray runs per user; launching it again forwards the request to the running one.
Flags you always want go in ~/.config/penguink/args.
"""
import os
import re
import shlex
import signal
import sys
from pathlib import Path

from PyQt6.QtCore import QProcess, Qt, QTimer
from PyQt6.QtGui import QColor, QGuiApplication, QIcon, QImage, QPainter, QPixmap
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QHBoxLayout, QLabel, QMenu,
                             QPlainTextEdit, QPushButton, QSystemTrayIcon, QVBoxLayout, QWidget)

HERE = Path(__file__).resolve().parent
CONF = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "penguink"
ARGS_FILE = CONF / "args"
AUTOSTART = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "autostart" / "penguink.desktop"
SOCKET = f"penguink-tray-{os.getuid()}"
LOG_LINES = 2000


def saved_args():
    try:
        return shlex.split(ARGS_FILE.read_text())
    except (OSError, ValueError):
        return []


def set_saved_flag(flag, on):
    """add or remove one flag in ~/.config/penguink/args, keeping the others"""
    args = [a for a in saved_args() if a != flag] + ([flag] if on else [])
    ARGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ARGS_FILE.write_text(shlex.join(args) + "\n")


class LogWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Penguink log")
        self.setWindowIcon(app_icon())
        self.resize(820, 460)
        self.text = QPlainTextEdit(readOnly=True)
        self.text.setMaximumBlockCount(LOG_LINES)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        f = self.text.font()
        f.setFamily("monospace")
        self.text.setFont(f)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.text)

    def add(self, line):
        self.text.appendPlainText(line)


def app_icon():
    return QIcon.fromTheme("penguink", QIcon(str(HERE / "static" / "icon.svg")))


def tray_icon(name):
    """One-colour tray icon like the Breeze ones. Installed: by theme name, so Plasma recolours
    it to the panel's text colour (and on light/dark switches). From source: the SVG coloured
    with the desktop's text colour."""
    if QIcon.hasThemeIcon(name):
        return QIcon.fromTheme(name)
    svg = (HERE / "static" / f"{name}.svg").read_text()
    svg = svg.replace("#232629", QApplication.palette().windowText().color().name())
    svg = svg.replace('width="22" height="22"', 'width="64" height="64"')
    pm = QPixmap()
    pm.loadFromData(svg.encode(), "SVG")
    return QIcon(pm)


def qr_pixmap(text, size, dpr=1.0):
    """QR code for text, black on white with a quiet zone, about size px (None without python3-qrcode)"""
    try:
        import qrcode
    except ImportError:
        return None
    qr = qrcode.QRCode(border=3, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(text)
    qr.make(fit=True)
    m = qr.get_matrix()
    n = len(m)
    cell = max(1, int(size * dpr) // n)
    img = QImage(n * cell, n * cell, QImage.Format.Format_RGB32)
    img.fill(QColor("white"))
    p = QPainter(img)
    for y, row in enumerate(m):
        for x, dark in enumerate(row):
            if dark:
                p.fillRect(x * cell, y * cell, cell, cell, QColor("black"))
    p.end()
    pm = QPixmap.fromImage(img)
    pm.setDevicePixelRatio(dpr)
    return pm


CERT_HELP = ("<b>First time on this tablet</b> (needed once for HTTPS):<br>"
             "1. Scan, accept the browser's warning and allow the download.<br>"
             "2. <b>iPad / iPhone:</b> Settings → <i>Profile Downloaded</i> → Install, then Settings → General → "
             "About → Certificate Trust Settings → turn on <i>Penguink local CA</i>.<br>"
             "&nbsp;&nbsp;&nbsp;<b>Android:</b> Settings → Security → Encryption &amp; credentials → "
             "Install a certificate → CA certificate.<br>"
             "3. Untick this box and scan the address code.")


class ConnectWindow(QWidget):
    """Big QR code of the tablet address: scan it with the tablet's camera to open Penguink."""
    QR_SIZE = 320

    def __init__(self, tray):
        super().__init__()
        self.tray = tray
        self.setWindowTitle("Connect a tablet · Penguink")
        self.setWindowIcon(app_icon())
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(12)
        self.head = QLabel()
        f = self.head.font(); f.setPointSizeF(f.pointSizeF() * 1.35); f.setBold(True); self.head.setFont(f)
        self.head.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub = QLabel()
        self.sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub.setWordWrap(True)
        self.qr = QLabel()
        self.qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr.setMinimumSize(self.QR_SIZE, self.QR_SIZE)
        self.qr.setStyleSheet("background: white; border-radius: 14px; color: black;")
        self.url = QLabel()
        self.url.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.url.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        f = self.url.font(); f.setPointSizeF(f.pointSizeF() * 1.2); self.url.setFont(f)
        self.pick = QComboBox()            # several network addresses: choose the tablet's network
        self.pick.currentIndexChanged.connect(self.update_qr)
        self.cert = QCheckBox("First time on this tablet: install the security certificate")
        self.cert.toggled.connect(self.update_qr)
        self.help = QLabel(CERT_HELP)
        self.help.setWordWrap(True)
        self.copy = QPushButton("Copy address")
        self.copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.current()))
        self.start = QPushButton("Start Penguink")
        self.start.clicked.connect(lambda: self.tray.start())
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        btns = QHBoxLayout()
        btns.addWidget(self.copy); btns.addWidget(self.start); btns.addStretch(1); btns.addWidget(close)
        for w in (self.head, self.sub, self.qr, self.url, self.pick, self.cert, self.help):
            lay.addWidget(w)
        lay.addLayout(btns)
        self.setFixedWidth(self.QR_SIZE + 140)

    def current(self):
        base = self.pick.currentText()
        return base + "/ca.crt" if self.cert.isChecked() and base.startswith("https:") else base

    def refresh(self):
        """called when the server's state or addresses change"""
        urls = self.tray.urls if self.tray.running() else []
        if [self.pick.itemText(i) for i in range(self.pick.count())] != urls:
            self.pick.blockSignals(True)
            self.pick.clear()
            self.pick.addItems(urls)
            self.pick.blockSignals(False)
        self.pick.setVisible(len(urls) > 1)
        https = bool(urls) and urls[0].startswith("https:")
        self.cert.setVisible(https)
        if not https:
            self.cert.setChecked(False)
        self.start.setVisible(not self.tray.running())
        self.copy.setEnabled(bool(urls))
        self.update_qr()

    def update_qr(self):
        urls = self.tray.urls if self.tray.running() else []
        cert = self.cert.isChecked() and self.cert.isVisible()
        self.help.setVisible(cert)
        if not self.tray.running():
            self.head.setText("Penguink is not running")
            self.sub.setText("Start it, then scan the code with your tablet.")
            self.qr.clear(); self.url.clear()
            return
        if not urls:
            self.head.setText("Starting…")
            self.sub.setText("If a screen-sharing dialog is open, choose the screen first.")
            self.qr.clear(); self.url.clear()
            return
        text = self.current()
        self.head.setText("Install the certificate" if cert else "Scan with your tablet")
        self.sub.setText("Open the camera on the tablet or phone and point it at the code."
                         + ("" if len(urls) < 2 else " Pick the address of the network the tablet is on."))
        pm = qr_pixmap(text, self.QR_SIZE - 20, self.devicePixelRatioF())
        if pm is None:
            self.qr.setText("Install python3-qrcode to show a QR code.\nOpen the address below instead.")
        else:
            self.qr.setPixmap(pm)
        self.url.setText(text)
        self.adjustSize()

    def present(self):
        self.refresh()
        self.show()
        self.raise_()
        self.activateWindow()


class Tray:
    def __init__(self, app, first_args):
        self.app = app
        self.proc = None
        self.urls = []
        self.clients = 0
        self.stats = ""
        self.buf = b""
        self.stopping = False
        self.log = LogWindow()
        self.connect_win = ConnectWindow(self)

        self.icon_on = tray_icon("penguink-symbolic")
        self.icon_off = tray_icon("penguink-off-symbolic")
        self.icon_app = app_icon()          # notifications

        self.tray = QSystemTrayIcon(self.icon_off)
        self.tray.setToolTip("Penguink")
        self.menu = QMenu()
        self.a_status = self.menu.addAction("Stopped")
        self.a_status.setEnabled(False)
        self.a_qr = self.menu.addAction("Connect a tablet (QR code)…", self.show_connect)
        self.a_url = self.menu.addAction("Copy tablet address", self.copy_url)
        self.menu.addSeparator()
        self.a_toggle = self.menu.addAction("Start", self.toggle)
        self.menu.addAction("Start and choose screen to share…", lambda: self.restart(["--choose-screen"]))
        self.menu.addSeparator()
        self.a_https = self.menu.addAction("Secure connection (HTTPS, for smooth video)")
        self.a_https.setCheckable(True)
        self.a_https.setChecked("--https" in saved_args())
        self.a_https.toggled.connect(self.set_https)
        self.menu.addAction("Show log", self.show_log)
        self.a_auto = self.menu.addAction("Start at login")
        self.a_auto.setCheckable(True)
        self.a_auto.setChecked(AUTOSTART.exists())
        self.a_auto.toggled.connect(self.set_autostart)
        self.menu.addSeparator()
        self.menu.addAction("Quit", self.quit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.on_click)
        self.tray.messageClicked.connect(self.show_connect)
        self.tray.show()

        self.ipc = QLocalServer()
        QLocalServer.removeServer(SOCKET)
        self.ipc.listen(SOCKET)
        self.ipc.newConnection.connect(self.on_ipc)

        self.refresh()
        self.start(first_args)

    # ------------------------------------------------------------ server process
    def running(self):
        return self.proc is not None and self.proc.state() != QProcess.ProcessState.NotRunning

    def start(self, extra=()):
        if self.running():
            return
        self.urls, self.clients, self.stats, self.buf = [], 0, "", b""
        self.stopping = False
        self.proc = QProcess()
        self.proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self.on_output)
        self.proc.finished.connect(self.on_finished)
        args = [str(HERE / "server.py")] + saved_args() + list(extra)
        self.log.add(f"$ {sys.executable} {' '.join(shlex.quote(a) for a in args)}")
        self.proc.start(sys.executable, args)
        self.refresh()

    def stop(self):
        if not self.running():
            return
        self.stopping = True
        self.proc.terminate()
        if not self.proc.waitForFinished(3000):
            self.proc.kill()
            self.proc.waitForFinished(1000)

    def restart(self, extra=()):
        self.stop()
        self.start(extra)

    def toggle(self):
        self.stop() if self.running() else self.start()

    def on_output(self):
        self.buf += bytes(self.proc.readAllStandardOutput())
        *lines, self.buf = self.buf.split(b"\n")
        for raw in lines:
            line = raw.decode(errors="replace").rstrip()
            self.log.add(line)
            m = re.match(r"\s*Wi-Fi:\s+(\S+)", line)
            if m:
                self.urls.append(m.group(1))
                if len(self.urls) == 1:
                    self.tray.showMessage("Penguink is running",
                                          f"Open on the tablet:  {m.group(1)}\n"
                                          "Click here for a QR code to scan.", self.icon_app, 8000)
            elif line.startswith("client connected"):
                self.clients += 1
            elif line.startswith("client disconnected"):
                self.clients = max(0, self.clients - 1)
            elif line.startswith("wayland stream:"):
                m = re.search(r"sent ([\d.]+) fps", line)
                self.stats = f"{m.group(1)} fps to tablet" if m else ""
            elif line.startswith("Wayland: choose the screen"):
                self.tray.showMessage("Penguink", "Choose the screen to share in the dialog.", self.icon_app, 6000)
        self.refresh()

    def on_finished(self, code, _status):
        if not self.stopping:
            tail = self.log.text.toPlainText().strip().splitlines()[-3:]
            self.tray.showMessage("Penguink stopped unexpectedly",
                                  "\n".join(tail) or f"exit code {code}",
                                  QSystemTrayIcon.MessageIcon.Warning, 10000)
        self.proc = None
        self.urls, self.clients, self.stats = [], 0, ""
        self.refresh()

    # ------------------------------------------------------------ UI
    def refresh(self):
        on = self.running()
        self.tray.setIcon(self.icon_on if on else self.icon_off)
        if not on:
            status = "Stopped"
        elif not self.urls:
            status = "Starting…"
        else:
            status = f"Running · {self.urls[0]}"
        details = []
        if on and self.clients:
            details.append(f"{self.clients} tablet{'s' if self.clients > 1 else ''} connected")
        if on and self.stats and self.clients:
            details.append(self.stats)
        self.a_status.setText(status + (f"  ({', '.join(details)})" if details else ""))
        self.a_toggle.setText("Stop" if on else "Start")
        self.a_url.setEnabled(bool(on and self.urls))
        self.tray.setToolTip("Penguink\n" + status + ("\n" + "\n".join(details) if details else ""))
        if self.connect_win.isVisible():
            self.connect_win.refresh()

    def on_click(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:      # left click: open the menu
            self.menu.popup(self.tray.geometry().center() if not self.tray.geometry().isEmpty()
                            else QGuiApplication.primaryScreen().geometry().center())
        elif reason == QSystemTrayIcon.ActivationReason.MiddleClick:
            self.toggle()

    def copy_url(self):
        if self.urls:
            QGuiApplication.clipboard().setText(self.urls[0])
            self.tray.showMessage("Penguink", f"Copied {self.urls[0]}", self.icon_app, 3000)

    def show_connect(self):
        self.connect_win.present()

    def show_log(self):
        self.log.show()
        self.log.raise_()
        self.log.activateWindow()

    def set_https(self, on):
        set_saved_flag("--https", on)
        if self.running():
            self.restart()

    @staticmethod
    def write_autostart():
        AUTOSTART.parent.mkdir(parents=True, exist_ok=True)
        AUTOSTART.write_text("[Desktop Entry]\nType=Application\nName=Penguink\n"
                             "Exec=penguink-tray\nIcon=penguink\nX-GNOME-Autostart-enabled=true\n")

    def set_autostart(self, on):
        if on:
            self.write_autostart()
        else:
            AUTOSTART.unlink(missing_ok=True)

    def on_ipc(self):
        sock = self.ipc.nextPendingConnection()
        sock.waitForReadyRead(1000)
        args = shlex.split(bytes(sock.readAll()).decode())
        sock.disconnectFromServer()
        if "--quit" in args:
            self.quit()
        elif "--stop" in args:
            self.stop()
        elif args:
            self.restart(args)
        else:       # launched again (app menu, pinned icon): start if needed and show the QR code
            self.start()
            self.show_connect()

    def quit(self):
        self.stop()
        self.ipc.close()
        self.tray.hide()
        self.app.quit()


def forward_to_running(args):
    """If a tray already runs, hand it our request and return True."""
    sock = QLocalSocket()
    sock.connectToServer(SOCKET)
    if not sock.waitForConnected(300):
        return False
    sock.write(shlex.join(args).encode())
    sock.flush()
    sock.waitForBytesWritten(1000)
    sock.disconnectFromServer()
    return True


def migrate_config():
    """penguink was called penbridge: move its settings folder and login autostart entry"""
    old = CONF.parent / "penbridge"
    if old.is_dir() and not CONF.exists():
        try:
            old.rename(CONF)
        except OSError:
            pass
    old_auto = AUTOSTART.parent / "penbridge.desktop"
    if old_auto.exists():
        old_auto.unlink(missing_ok=True)
        Tray.write_autostart()


def main():
    migrate_config()
    args = sys.argv[1:]
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Penguink")
    app.setDesktopFileName("penguink")
    app.setQuitOnLastWindowClosed(False)
    if forward_to_running(args):
        return 0
    if args and args[0] in ("--stop", "--quit"):
        print("Penguink tray is not running")
        return 0
    if not QSystemTrayIcon.isSystemTrayAvailable():
        print("No system tray found; use the 'penguink' command instead.", file=sys.stderr)
        return 1
    tray = Tray(app, args)
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: tray.quit())
    pulse = QTimer()            # lets Python see Ctrl+C / SIGTERM while Qt's loop runs
    pulse.start(300)
    pulse.timeout.connect(lambda: None)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
