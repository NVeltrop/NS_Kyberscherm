"""
NS vertrektijden + activiteitenposters voor een informatiescherm.

Installeren:   pip install PyQt6 PyQt6-WebEngine
Starten:       python ns_scherm.py
Direct starten (kiosk, met opgeslagen instellingen):  python ns_scherm.py --start
Stoppen van het scherm: toets Esc
"""
import json
import socket
import sys
import threading
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QGuiApplication, QPixmap
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox,
    QStackedLayout, QVBoxLayout, QWidget,
)

SETTINGS_FILE = Path.home() / "ns_scherm_instellingen.json"
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp"}

DEFAULTS = {
    "ns_url": (
        "https://www.mfep-p.cla.ns.nl/avt-external-screens/nl/treinen/vertrektijden"
        "?stationId=DT&columns=2&rows=7&header=Delft&footer=&clock=true"
        "&headerLogo=true&footerLogo=false"
    ),
    "ns_seconds": 30,
    "poster_seconds": 10,
    "poster_folder": "",
    "alternate": True,          # na elke poster terug naar NS
    "screen_index": 0,
    "samsung_enabled": False,
    "samsung_ip": "192.168.1.100",
    "samsung_id": 255,          # 255 (0xFF) = alle schermen
    "samsung_input": "HDMI 1",
    "samsung_power_on_start": True,
    "samsung_power_off_stop": False,
}

# Samsung MDC input-source codes (controleer in de MDC-handleiding van je model)
SAMSUNG_INPUTS = {"HDMI 1": 0x21, "HDMI 2": 0x23, "HDMI 3": 0x31, "DisplayPort": 0x25}


# ----------------------------------------------------------------------------
# Samsung MDC (via RJ45 / TCP poort 1515)
# ----------------------------------------------------------------------------
def mdc_send(ip, display_id, command, data, port=1515, timeout=3):
    payload = bytes([command, display_id, len(data)]) + bytes(data)
    packet = b"\xAA" + payload + bytes([sum(payload) & 0xFF])
    with socket.create_connection((ip, port), timeout=timeout) as s:
        s.sendall(packet)
        try:
            return s.recv(64)
        except socket.timeout:
            return b""


def samsung_power(cfg, on):
    mdc_send(cfg["samsung_ip"], cfg["samsung_id"], 0x11, [1 if on else 0])


def samsung_set_input(cfg):
    mdc_send(cfg["samsung_ip"], cfg["samsung_id"], 0x14, [SAMSUNG_INPUTS[cfg["samsung_input"]]])


def run_in_thread(func, *args):
    def wrapper():
        try:
            func(*args)
        except Exception as e:  # netwerkfouten mogen het programma niet stoppen
            print("Samsung fout:", e)
    threading.Thread(target=wrapper, daemon=True).start()


# ----------------------------------------------------------------------------
# Het scherm dat op de monitor getoond wordt
# ----------------------------------------------------------------------------
class DisplayWindow(QWidget):
    closed = pyqtSignal()

    def __init__(self, cfg, screen):
        super().__init__()
        self.cfg = cfg
        self.setStyleSheet("background-color: black;")
        self.setCursor(Qt.CursorShape.BlankCursor)
        self.setScreen(screen)
        self.setGeometry(screen.geometry())

        self.web = QWebEngineView()
        self.web.load(QUrl(cfg["ns_url"]))
        self.poster = QLabel()
        self.poster.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout = QStackedLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.web)
        layout.addWidget(self.poster)
        self.layout_ = layout

        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.next_step)

        self.posters = []
        self.idx = 0
        self.ns_next = True
        self.showFullScreen()
        self.next_step()

    def scan_posters(self):
        folder = Path(self.cfg["poster_folder"])
        if not folder.is_dir():
            return []
        return sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_EXT)

    def next_step(self):
        if self.ns_next:
            self.posters = self.scan_posters()   # nieuwe posters worden vanzelf opgepakt
            if self.idx >= len(self.posters):
                self.idx = 0
            self.layout_.setCurrentWidget(self.web)
            self.timer.start(self.cfg["ns_seconds"] * 1000)
            self.ns_next = not self.posters       # geen posters? blijf bij NS
            if not self.posters:
                self.web.reload()
            return

        # poster tonen
        path = self.posters[self.idx]
        pix = QPixmap(str(path))
        if not pix.isNull():
            self.poster.setPixmap(pix.scaled(
                self.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation))
        self.layout_.setCurrentWidget(self.poster)
        self.web.reload()                         # NS-pagina op de achtergrond verversen
        self.idx += 1
        if self.cfg["alternate"] or self.idx >= len(self.posters):
            self.ns_next = True
        self.timer.start(self.cfg["poster_seconds"] * 1000)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()

    def closeEvent(self, event):
        self.timer.stop()
        self.closed.emit()
        super().closeEvent(event)


# ----------------------------------------------------------------------------
# Instellingen-GUI
# ----------------------------------------------------------------------------
class SettingsWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("NS + Posters scherm")
        self.display = None
        cfg = dict(DEFAULTS)
        if SETTINGS_FILE.exists():
            try:
                cfg.update(json.loads(SETTINGS_FILE.read_text()))
            except Exception:
                pass

        main = QVBoxLayout(self)

        # --- Weergave
        box = QGroupBox("Weergave")
        f = QFormLayout(box)
        self.ns_seconds = QSpinBox(); self.ns_seconds.setRange(1, 3600)
        self.ns_seconds.setSuffix(" sec"); self.ns_seconds.setValue(cfg["ns_seconds"])
        self.poster_seconds = QSpinBox(); self.poster_seconds.setRange(1, 3600)
        self.poster_seconds.setSuffix(" sec"); self.poster_seconds.setValue(cfg["poster_seconds"])
        self.alternate = QCheckBox("Na elke poster weer de NS-tijden tonen")
        self.alternate.setChecked(cfg["alternate"])
        self.ns_url = QLineEdit(cfg["ns_url"])
        f.addRow("Duur NS-vertrektijden:", self.ns_seconds)
        f.addRow("Duur per poster:", self.poster_seconds)
        f.addRow("", self.alternate)
        f.addRow("NS-link:", self.ns_url)

        folder_row = QHBoxLayout()
        self.folder = QLineEdit(cfg["poster_folder"])
        b = QPushButton("Bladeren…"); b.clicked.connect(self.pick_folder)
        folder_row.addWidget(self.folder); folder_row.addWidget(b)
        f.addRow("Map met posters:", folder_row)
        main.addWidget(box)

        # --- Monitor (HDMI)
        box2 = QGroupBox("Beeldscherm (HDMI-uitvoer van deze computer)")
        f2 = QFormLayout(box2)
        row = QHBoxLayout()
        self.screen_combo = QComboBox()
        r = QPushButton("Vernieuw"); r.clicked.connect(self.fill_screens)
        row.addWidget(self.screen_combo, 1); row.addWidget(r)
        f2.addRow("Toon op:", row)
        main.addWidget(box2)
        self.fill_screens(cfg["screen_index"])

        # --- Samsung
        self.box3 = QGroupBox("Samsung PH55F-P aansturen via netwerk (RJ45 / MDC)")
        self.box3.setCheckable(True); self.box3.setChecked(cfg["samsung_enabled"])
        f3 = QFormLayout(self.box3)
        self.s_ip = QLineEdit(cfg["samsung_ip"])
        self.s_id = QSpinBox(); self.s_id.setRange(0, 255); self.s_id.setValue(cfg["samsung_id"])
        self.s_input = QComboBox(); self.s_input.addItems(SAMSUNG_INPUTS.keys())
        self.s_input.setCurrentText(cfg["samsung_input"])
        self.s_on = QCheckBox("Scherm aanzetten + ingang kiezen bij starten")
        self.s_on.setChecked(cfg["samsung_power_on_start"])
        self.s_off = QCheckBox("Scherm uitzetten bij stoppen")
        self.s_off.setChecked(cfg["samsung_power_off_stop"])
        test = QPushButton("Test verbinding (aanzetten + ingang)")
        test.clicked.connect(self.test_samsung)
        f3.addRow("IP-adres:", self.s_ip)
        f3.addRow("Scherm-ID (255 = alle):", self.s_id)
        f3.addRow("HDMI-ingang van de Samsung:", self.s_input)
        f3.addRow("", self.s_on); f3.addRow("", self.s_off); f3.addRow("", test)
        main.addWidget(self.box3)

        start = QPushButton("▶  Start")
        start.setMinimumHeight(40)
        start.clicked.connect(self.start)
        main.addWidget(start)
        main.addWidget(QLabel("Tijdens het afspelen: druk op Esc om te stoppen."))

    def fill_screens(self, index=None):
        current = self.screen_combo.currentIndex() if index is None or index is False else index
        self.screen_combo.clear()
        for i, s in enumerate(QGuiApplication.screens()):
            g = s.geometry()
            self.screen_combo.addItem(f"{i + 1}: {s.name()} ({g.width()}x{g.height()})")
        if 0 <= current < self.screen_combo.count():
            self.screen_combo.setCurrentIndex(current)

    def pick_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Kies de map met posters", self.folder.text())
        if d:
            self.folder.setText(d)

    def collect(self):
        return {
            "ns_url": self.ns_url.text().strip(),
            "ns_seconds": self.ns_seconds.value(),
            "poster_seconds": self.poster_seconds.value(),
            "poster_folder": self.folder.text().strip(),
            "alternate": self.alternate.isChecked(),
            "screen_index": self.screen_combo.currentIndex(),
            "samsung_enabled": self.box3.isChecked(),
            "samsung_ip": self.s_ip.text().strip(),
            "samsung_id": self.s_id.value(),
            "samsung_input": self.s_input.currentText(),
            "samsung_power_on_start": self.s_on.isChecked(),
            "samsung_power_off_stop": self.s_off.isChecked(),
        }

    def test_samsung(self):
        cfg = self.collect()
        try:
            samsung_power(cfg, True)
            samsung_set_input(cfg)
            QMessageBox.information(self, "Samsung", "Commando's verstuurd.")
        except Exception as e:
            QMessageBox.warning(self, "Samsung", f"Geen verbinding:\n{e}")

    def start(self):
        cfg = self.collect()
        SETTINGS_FILE.write_text(json.dumps(cfg, indent=2))
        if cfg["poster_folder"] and not Path(cfg["poster_folder"]).is_dir():
            QMessageBox.warning(self, "Posters", "De map met posters bestaat niet.")
            return

        if cfg["samsung_enabled"] and cfg["samsung_power_on_start"]:
            def init():
                samsung_power(cfg, True)
                samsung_set_input(cfg)
            run_in_thread(init)

        screens = QGuiApplication.screens()
        screen = screens[cfg["screen_index"]] if cfg["screen_index"] < len(screens) else screens[0]
        self.cfg_running = cfg
        self.display = DisplayWindow(cfg, screen)
        self.display.closed.connect(self.on_display_closed)
        self.hide()

    def on_display_closed(self):
        cfg = self.cfg_running
        if cfg["samsung_enabled"] and cfg["samsung_power_off_stop"]:
            run_in_thread(samsung_power, cfg, False)
        self.show()


def main():
    app = QApplication(sys.argv)
    w = SettingsWindow()
    w.show()
    if "--start" in sys.argv:
        QTimer.singleShot(0, w.start)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()