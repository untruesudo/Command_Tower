"""
Command Tower – System Monitor HUD
Cross-platform rewrite (Windows / macOS / Linux)

Dependencies:
    pip install PyQt6 psutil requests
    pip install gputil          # optional – better GPU stats on Nvidia
    pip install pyobjc-framework-IOKit  # optional – macOS GPU fallback
"""

import sys
import os
import math
import time
import random
import logging
import platform
import pathlib
import subprocess
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import psutil
import requests

from PyQt6.QtWidgets import (
    QApplication, QWidget, QGridLayout, QVBoxLayout,
    QHBoxLayout, QLabel, QSizeGrip, QPushButton,
)
from PyQt6.QtGui import (
    QPainter, QColor, QFont, QPen, QPainterPath, QIcon,
)
from PyQt6.QtCore import QTimer, Qt, QPoint, QRectF, QThread, pyqtSignal

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

_LOG_DIR = pathlib.Path.home() / ".command_tower"
_LOG_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    filename=str(_LOG_DIR / "system_errors.log"),
    level=logging.ERROR,
    format="%(asctime)s:%(levelname)s:%(message)s",
)
log = logging.getLogger(__name__)

_CYBER_LOG = _LOG_DIR / "cyber_log.txt"


# ---------------------------------------------------------------------------
# Resource helper (PyInstaller-compatible)
# ---------------------------------------------------------------------------

def resource_path(relative: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.abspath("."))
    return os.path.join(base, relative)


# ENSURE THIS MATCHES YOUR ACTUAL ICON FILE NAME
ICON_FILE = "CommandTower.ico"


# ---------------------------------------------------------------------------
# Theme system
# ---------------------------------------------------------------------------

@dataclass
class Theme:
    name: str
    primary: QColor
    secondary: QColor
    bg_glow: QColor
    text: QColor
    alert: QColor


THEMES: dict[str, Theme] = {
    "BLUE": Theme(
        name="BLUE",
        primary=QColor(0, 200, 255),
        secondary=QColor(0, 200, 255, 100),
        bg_glow=QColor(0, 100, 255, 20),
        text=QColor(255, 255, 255, 200),
        alert=QColor(255, 50, 50),
    ),
    "RED": Theme(
        name="RED",
        primary=QColor(255, 50, 50),
        secondary=QColor(255, 50, 50, 100),
        bg_glow=QColor(255, 0, 0, 20),
        text=QColor(255, 200, 200, 200),
        alert=QColor(255, 200, 50),
    ),
    "GREEN": Theme(
        name="GREEN",
        primary=QColor(0, 255, 100),
        secondary=QColor(0, 255, 100, 100),
        bg_glow=QColor(0, 180, 60, 20),
        text=QColor(200, 255, 220, 200),
        alert=QColor(255, 200, 0),
    ),
    "AMBER": Theme(
        name="AMBER",
        primary=QColor(255, 180, 0),
        secondary=QColor(255, 180, 0, 100),
        bg_glow=QColor(200, 120, 0, 20),
        text=QColor(255, 230, 180, 200),
        alert=QColor(255, 80, 0),
    ),
}

# Active theme – accessed by all widgets via theme()
_active_theme: Theme = THEMES["BLUE"]


def theme() -> Theme:
    return _active_theme


def set_theme(name: str) -> None:
    global _active_theme
    if name in THEMES:
        _active_theme = THEMES[name]


# ---------------------------------------------------------------------------
# Platform helpers
# ---------------------------------------------------------------------------

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"


def _ping_cmd(host: str) -> list[str]:
    """Return an OS-appropriate ping command."""
    if _OS == "Windows":
        return ["ping", "-n", "1", host]
    return ["ping", "-c", "1", "-W", "1", host]


def _parse_ping_ms(output: str) -> float:
    """Extract round-trip ms from ping output on any platform."""
    for marker in ("time=", "time<"):
        if marker in output:
            try:
                return float(output.split(marker)[1].split("ms")[0].strip())
            except (IndexError, ValueError):
                pass
    return 0.0


def _subprocess_flags() -> dict:
    """
    AGGRESSIVE WINDOW SUPPRESSION [NUCLEAR OPTION]
    This creates a StartupInfo object that specifically instructs Windows
    to hide the window (SW_HIDE) before it is even created.
    """
    if _OS == "Windows":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        return {
            "startupinfo": startupinfo,
            "creationflags": subprocess.CREATE_NO_WINDOW
        }
    return {}


# ---------------------------------------------------------------------------
# GPU detection
# ---------------------------------------------------------------------------

def _get_gpu_temperature() -> int:
    """
    Try multiple backends in order:
      1. GPUtil (cross-platform Nvidia)
      2. nvidia-smi (fallback Nvidia)
      3. psutil sensors (Linux)
      4. 0 (unknown / no GPU)
    """
    # --- GPUtil ---
    try:
        import GPUtil  # type: ignore
        gpus = GPUtil.getGPUs()
        if gpus:
            return int(gpus[0].temperature)
    except Exception:
        pass

    # --- nvidia-smi ---
    try:
        # Use Popen with aggressive flags instead of check_output
        proc = subprocess.Popen(
            ["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_subprocess_flags(),
        )
        out, _ = proc.communicate(timeout=2)
        raw = out.decode().strip()
        return int(raw)
    except ValueError as exc:
        log.error("nvidia-smi returned unexpected output: %s", exc)
    except Exception:
        pass

    # --- psutil sensors (Linux) ---
    try:
        sensors = psutil.sensors_temperatures()
        for key in ("amdgpu", "radeon", "nouveau", "nvidia"):
            if key in sensors and sensors[key]:
                return int(sensors[key][0].current)
    except Exception:
        pass

    return 0


# ---------------------------------------------------------------------------
# Worker threads
# ---------------------------------------------------------------------------

class GPUWorker(QThread):
    result = pyqtSignal(int)

    def run(self) -> None:
        try:
            self.result.emit(_get_gpu_temperature())
        except Exception as exc:
            log.error("GPUWorker: %s", exc)
            self.result.emit(0)


class PingWorker(QThread):
    result = pyqtSignal(float)

    def run(self) -> None:
        try:
            cmd = _ping_cmd("8.8.8.8")

            # REFACTOR: Switched from check_output to Popen.
            # check_output often ignores flags and flashes windows.
            # Popen with STARTUPINFO is much more reliable at staying hidden.
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                **_subprocess_flags()
            )
            out, _ = proc.communicate()

            decoded_out = out.decode(errors="replace")
            self.result.emit(_parse_ping_ms(decoded_out))
        except Exception as exc:
            log.error("PingWorker: %s", exc)
            self.result.emit(0.0)


class GeoWorker(QThread):
    result = pyqtSignal(dict)
    _GEO_URL = "https://ipinfo.io/json"

    def run(self) -> None:
        try:
            resp = requests.get(self._GEO_URL, timeout=5)
            resp.raise_for_status()
            data = resp.json()
            # Normalise to the shape the rest of the app expects
            normalised = {
                "query": data.get("ip", ""),
                "city": data.get("city", "Unknown"),
                "countryCode": data.get("country", "??"),
            }
            self.result.emit(normalised)
        except Exception as exc:
            log.error("GeoWorker: %s", exc)
            self.result.emit({})


# ---------------------------------------------------------------------------
# Draggable mixin
# ---------------------------------------------------------------------------

class DraggableMixin:
    """Mix into QWidget subclasses to add frameless-window dragging."""

    _drag_origin: Optional[QPoint] = None

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.globalPosition().toPoint()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_origin and event.buttons() == Qt.MouseButton.LeftButton:
            delta = event.globalPosition().toPoint() - self._drag_origin
            self.move(self.x() + delta.x(), self.y() + delta.y())
            self._drag_origin = event.globalPosition().toPoint()

    def mouseReleaseEvent(self, event) -> None:
        self._drag_origin = None


# ---------------------------------------------------------------------------
# Shared paint helpers
# ---------------------------------------------------------------------------

def _mono_font(size: int, bold: bool = False) -> QFont:
    f = QFont("Monospace", size)
    if bold:
        f.setWeight(QFont.Weight.Bold)
    return f


# ---------------------------------------------------------------------------
# UI Components
# ---------------------------------------------------------------------------

class GlassPanelContainer(QWidget):
    """Dark translucent panel with a subtle grid overlay."""

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        p.setBrush(QColor(12, 12, 16, 230))
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.drawRect(0, 0, w - 1, h - 1)
        p.setPen(QPen(QColor(255, 255, 255, 5), 1))
        for x in range(0, w, 20):
            p.drawLine(x, 0, x, h)
        for y in range(0, h, 20):
            p.drawLine(0, y, w, y)


class RetroGrip(QSizeGrip):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setFixedSize(15, 15)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(theme().text, 1))
        w, h = self.width(), self.height()
        for i in range(3):
            off = i * 4
            p.drawLine(w - off, h, w, h - off)


class SleekTitleBar(QWidget):
    """Custom title bar with REC button, title, theme switcher, and window controls."""

    def __init__(self, parent: "GlassMonitorHUD") -> None:
        super().__init__(parent)
        self._hud = parent
        self.setFixedHeight(30)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QHBoxLayout()
        layout.setContentsMargins(10, 0, 10, 0)
        layout.setSpacing(5)
        self.setLayout(layout)

        # REC / export button
        rec_btn = QPushButton("REC")
        rec_btn.setFixedSize(30, 20)
        rec_btn.setStyleSheet(
            "QPushButton { color: #ff5555; border: 1px solid #ff5555; font-size: 9px;"
            "  font-weight: bold; }"
            "QPushButton:hover { background: #ff5555; color: #000; }"
        )
        rec_btn.clicked.connect(self._hud.export_logs)

        title = QLabel("SYS_CMD // LEVEL_5")
        title.setStyleSheet(
            "color: rgba(255,255,255,150); font-family:'Courier New';"
            "font-size:11px; font-weight:bold;"
        )

        # Theme cycle button
        self.theme_btn = QPushButton("THEME")
        self.theme_btn.setFixedSize(42, 20)
        self.theme_btn.setStyleSheet(
            "QPushButton { color: rgba(255,255,255,120); border: 1px solid rgba(255,255,255,40);"
            "  font-size: 8px; font-weight: bold; background: transparent; }"
            "QPushButton:hover { color: #00e5ff; border-color: #00e5ff; }"
        )
        self.theme_btn.clicked.connect(self._cycle_theme)

        min_btn = QPushButton("–")
        min_btn.setFixedSize(20, 20)
        min_btn.clicked.connect(self._hud.showMinimized)
        min_btn.setStyleSheet(
            "QPushButton { color: rgba(255,255,255,150); background:transparent;"
            "  border:none; font-size:14px; font-weight:bold; }"
            "QPushButton:hover { color: #00e5ff; }"
        )

        close_btn = QPushButton("✕")
        close_btn.setFixedSize(20, 20)
        close_btn.clicked.connect(self._hud.close)
        close_btn.setStyleSheet(
            "QPushButton { color: rgba(255,255,255,150); background:transparent;"
            "  border:none; font-size:12px; }"
            "QPushButton:hover { color: #ff4444; }"
        )

        layout.addWidget(rec_btn)
        layout.addWidget(title)
        layout.addStretch()
        layout.addWidget(self.theme_btn)
        layout.addWidget(min_btn)
        layout.addWidget(close_btn)

    _theme_order = list(THEMES.keys())

    def _cycle_theme(self) -> None:
        current = theme().name
        idx = (self._theme_order.index(current) + 1) % len(self._theme_order)
        set_theme(self._theme_order[idx])
        # Tell the HUD the user has manually chosen a theme so auto-alert won't override it
        self._hud._user_locked_theme = True
        # Repaint the HUD *and* every child widget so no widget is left showing stale colours
        for widget in self._hud.findChildren(QWidget):
            widget.update()
        self._hud.update()


class SciFiBar(QWidget):
    """Animated segmented bar for CPU / RAM / GPU metrics."""

    def __init__(self, label: str = "DATA", unit: str = "%") -> None:
        super().__init__()
        self.label = label
        self.unit = unit
        self.value = 0.0
        self.target_value = 0.0
        self._hex_code = f"0x{random.randint(4096, 65535):04X}"
        self.setMinimumSize(80, 50)

    def update_target(self, new_val: float) -> None:
        self.target_value = float(new_val)

    def animate(self) -> None:
        diff = self.target_value - self.value
        if abs(diff) > 0.1:
            self.value += diff * 0.1
            self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = theme()
        w, h = self.width(), self.height()
        bar_y = int(h * 0.6)
        bar_h = max(3, h // 8)
        text_y = int(h * 0.45)

        font_size = max(8, h // 5)
        p.setFont(_mono_font(font_size, bold=True))
        p.setPen(t.primary)

        val_str = f"{int(self.value)}{self.unit}"
        val_w = p.fontMetrics().horizontalAdvance(val_str)
        p.drawText(w - val_w, text_y, val_str)

        label_str = f"// {self.label} [{self._hex_code}]" if w > 160 else f"// {self.label}"
        p.setClipRect(0, 0, w - val_w - 5, h)
        p.drawText(0, text_y, label_str)
        p.setClipping(False)

        # Background track
        p.setBrush(QColor(255, 255, 255, 20))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRect(0, bar_y, w, bar_h)

        # Filled segments
        seg_w = 4
        seg_count = max(1, w // seg_w)
        filled = int((min(max(self.value, 0), 100) / 100) * seg_count)
        for i in range(seg_count):
            p.setBrush(t.primary if i < filled else QColor(255, 255, 255, 10))
            p.drawRect(i * seg_w, bar_y, seg_w - 1, bar_h)


class SciFiDial(QWidget):
    """Circular arc dial for disk usage."""

    def __init__(self) -> None:
        super().__init__()
        self.value = 0
        self.setMinimumSize(60, 60)

    def set_value(self, val: int) -> None:
        self.value = val
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = theme()
        w, h = self.width(), self.height()
        rect = QRectF(10, 10, w - 20, h - 20)

        p.setPen(QPen(QColor(255, 255, 255, 30), 4))
        p.drawArc(rect, 0, 360 * 16)

        p.setPen(QPen(t.primary, 4))
        p.drawArc(rect, 90 * 16, int(-(self.value / 100) * 360 * 16))

        p.setPen(QPen(QColor(255, 255, 255, 150), 1))
        p.drawLine(w // 2 - 2, h // 2, w // 2 + 2, h // 2)
        p.drawLine(w // 2, h // 2 - 2, w // 2, h // 2 + 2)

        p.setPen(t.primary)
        p.setFont(_mono_font(8, bold=True))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, f"\n\nDISK\n{self.value}%")


class NodeMap(QWidget):
    """Interactive radar-style network connection map."""

    node_selected = pyqtSignal(dict)
    pop_out_requested = pyqtSignal()

    # Fake region labels for visualisation
    _REGIONS = ["US", "EU", "CN", "RU", "JP", "AU", "BR", "IN"]

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(150, 150)
        self.setMouseTracking(True)

        self.nodes: list[dict] = []
        self.conn_count = 0
        self._hit_zones: list[tuple] = []
        self._selected_idx: Optional[int] = None
        self._rotation = 0.0
        self._zoom = 1.0
        self._target_zoom = 1.0

        self.pop_btn = QPushButton("⇱", self)
        self.pop_btn.setFixedSize(20, 20)
        self.pop_btn.setStyleSheet(
            "QPushButton { color:rgba(255,255,255,100); background:transparent;"
            "  font-weight:bold; border:none; }"
            "QPushButton:hover { color:#00e5ff; }"
        )
        self.pop_btn.clicked.connect(self.pop_out_requested.emit)

    def resizeEvent(self, event) -> None:
        self.pop_btn.move(self.width() - 25, 5)
        super().resizeEvent(event)

    def update_data(self) -> None:
        try:
            conns = psutil.net_connections(kind="inet")
            self.conn_count = len(conns)
        except Exception:
            self.conn_count = random.randint(5, 20)

        target = min(self.conn_count, 30)

        while len(self.nodes) < target:
            self.nodes.append({
                "angle": random.uniform(0, 6.28),
                "dist": random.randint(20, 90),
                "size": random.randint(4, 6),
                "region": random.choice(self._REGIONS),
                "ip": (f"{random.randint(10, 200)}.{random.randint(0, 255)}"
                       f".{random.randint(0, 255)}.{random.randint(0, 255)}"),
                "id": random.randint(1000, 9999),
            })

        while len(self.nodes) > target:
            self.nodes.pop()

        if self._selected_idx is not None and self._selected_idx >= len(self.nodes):
            self._selected_idx = None
            self.node_selected.emit({})

    def animate(self) -> None:
        self._rotation += 0.005
        for node in self.nodes:
            node["angle"] += 0.01
        if abs(self._target_zoom - self._zoom) > 0.01:
            self._zoom += (self._target_zoom - self._zoom) * 0.2
        self.update()

    def wheelEvent(self, event) -> None:
        factor = 1.1 if event.angleDelta().y() > 0 else 0.9
        self._target_zoom = max(0.5, min(self._target_zoom * factor, 5.0))
        event.accept()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            for nx, ny, radius, idx, data in self._hit_zones:
                if math.hypot(pos.x() - nx, pos.y() - ny) < radius + 10:
                    self._selected_idx = idx
                    self.node_selected.emit(data)
                    return
            self._selected_idx = None
            self.node_selected.emit({})

        elif event.button() == Qt.MouseButton.RightButton:
            self._target_zoom = 1.0

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = theme()
        w, h = self.width(), self.height()
        cx, cy = w // 2, h // 2
        self._hit_zones = []

        base_scale = min(w, h) / 220
        scale = base_scale * self._zoom

        # Grid rings + crosshairs
        p.setPen(QPen(QColor(255, 255, 255, 10), 1))
        for r in (30, 60, 90):
            p.drawEllipse(QPoint(cx, cy), int(r * scale * 2), int(r * scale * 2))
        p.drawLine(cx, 0, cx, h)
        p.drawLine(0, cy, w, cy)

        # Centre dot
        p.setBrush(t.primary)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(cx - 3, cy - 3, 6, 6)

        p.setFont(_mono_font(6))
        for i, node in enumerate(self.nodes):
            dist = node["dist"] * scale
            x = cx + math.cos(node["angle"] + self._rotation) * dist
            y = cy + math.sin(node["angle"] + self._rotation) * dist
            vis_size = max(2, min(node["size"] * self._zoom, 10))
            self._hit_zones.append((x, y, vis_size, i, node))

            p.setPen(QPen(t.secondary, 1))
            p.drawLine(cx, cy, int(x), int(y))

            is_sel = (i == self._selected_idx)
            p.setBrush(t.alert if is_sel else t.primary)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(
                int(x - vis_size / 2), int(y - vis_size / 2),
                int(vis_size), int(vis_size),
            )

            if scale > 0.6:
                p.setPen(QColor(255, 255, 255, 150))
                p.drawText(int(x) + 8, int(y) + 2, node["region"])

            if is_sel:
                p.setPen(QPen(t.alert, 1))
                p.setBrush(Qt.BrushStyle.NoBrush)
                lock = vis_size + 10
                p.drawRect(int(x - lock / 2), int(y - lock / 2), int(lock), int(lock))
                p.drawText(int(x) + 8, int(y) - 5, node["ip"])

        p.setPen(t.text)
        p.setFont(_mono_font(8))
        p.drawText(5, 15, f"NODES: {self.conn_count}")
        p.drawText(5, 30, f"ZOOM: {int(self._zoom * 100)}%")
        if self._selected_idx is not None:
            p.setPen(t.alert)
            p.drawText(5, h - 5, "TARGET_LOCKED")


class NetworkIntel(QWidget):
    """Displays IP, location, latency and ping history graph."""

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(120, 80)
        self.ping: float = 0.0
        self.local_ip = "LOADING..."
        self.geo = "Scanning..."
        self.ping_hist: deque[float] = deque([0.0] * 30, maxlen=30)
        self._target_mode = False
        self._target_data: dict = {}

        self._ping_worker = PingWorker()
        self._ping_worker.result.connect(self._on_ping)

        self._geo_worker = GeoWorker()
        self._geo_worker.result.connect(self._on_geo)
        self._geo_worker.start()

    def set_target(self, node_data: dict) -> None:
        self._target_mode = bool(node_data)
        self._target_data = node_data
        self.update()

    def refresh(self) -> None:
        if not self._ping_worker.isRunning():
            self._ping_worker.start()

    def _on_ping(self, ms: float) -> None:
        self.ping = ms
        self.ping_hist.append(ms)
        self.update()

    def _on_geo(self, data: dict) -> None:
        if "query" in data:
            self.local_ip = data["query"]
        if "countryCode" in data:
            city = data.get("city", "Unknown")
            self.geo = f"{city}, {data['countryCode']}"
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = theme()
        w, h = self.width(), self.height()
        p.setFont(_mono_font(8))

        if self._target_mode:
            p.setPen(t.alert)
            p.drawText(0, 15, f"TARGET_ID: {self._target_data.get('id', 'UNK')}")
            p.setPen(t.text)
            p.drawText(0, 30, f"IP:  {self._target_data.get('ip', 'UNK')}")
            p.drawText(0, 45, f"REG: {self._target_data.get('region', 'UNK')}")
            p.drawText(0, 60, "STS: ACTIVE_CONN")
        else:
            p.setPen(t.text)
            p.drawText(0, 15, f"IP:  {self.local_ip}")
            p.drawText(0, 30, f"LOC: {self.geo}")
            p.drawText(0, 45, f"LATENCY: {self.ping:.0f} ms")

        # Ping history graph
        graph_y = 65
        graph_h = max(10, h - 70)
        p.setPen(QColor(255, 255, 255, 30))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(0, graph_y, w - 1, graph_h)

        if len(self.ping_hist) > 1:
            path = QPainterPath()
            max_ping = max(max(self.ping_hist), 100.0)
            step_x = w / len(self.ping_hist)
            for i, val in enumerate(self.ping_hist):
                x = i * step_x
                y = (graph_y + graph_h) - (val / max_ping) * graph_h
                path.moveTo(x, y) if i == 0 else path.lineTo(x, y)
            p.setPen(QPen(t.primary, 1))
            p.drawPath(path)


class HexRain(QWidget):
    """Matrix-style hex character rain, speed tied to network activity."""

    _CHARS = "0123456789ABCDEF"

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(80, 100)
        self._drops: list[list] = []  # [x, y, speed, char]
        self._intensity = 1.0

    def update_data(self, net_usage: float) -> None:
        self._intensity = 1.0 + min(net_usage / 100.0, 4.0)
        if len(self._drops) < 40:
            self._drops.append([
                random.randint(0, max(1, self.width())),
                random.randint(-50, 0),
                random.uniform(1, 3),
                random.choice(self._CHARS),
            ])

    def animate(self) -> None:
        w, h = self.width(), self.height()
        for drop in self._drops:
            drop[1] += drop[2] * self._intensity
            if drop[1] > h:
                drop[1] = random.randint(-20, 0)
                drop[0] = random.randint(0, max(1, w))
                drop[3] = random.choice(self._CHARS)
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        col = theme().primary
        for drop in self._drops:
            for i in range(5):
                alpha = 200 - (i * 40)
                if alpha > 0:
                    p.setPen(QColor(col.red(), col.green(), col.blue(), alpha))
                    p.drawText(int(drop[0]), int(drop[1] - i * 10), drop[3])


class WarpDrive(QWidget):
    """Star-field that accelerates with network throughput."""

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(100, 50)
        self._last_io = psutil.net_io_counters()
        self.current_speed = 0.0
        self._stars = [
            [random.randint(0, 400), random.randint(0, 80),
             random.random(), random.randint(1, 3)]
            for _ in range(60)
        ]

    def update_data(self) -> None:
        io = psutil.net_io_counters()
        total = (
                (io.bytes_recv - self._last_io.bytes_recv)
                + (io.bytes_sent - self._last_io.bytes_sent)
        )
        self._last_io = io
        self.current_speed = min(total / 50_000, 15.0)

    def animate(self) -> None:
        w, h = self.width(), self.height()
        cx, cy = w // 2, h // 2
        for s in self._stars:
            dx, dy = s[0] - cx, s[1] - cy
            dist = math.hypot(dx, dy) or 0.1
            spd = s[2] + self.current_speed * s[2] * 0.2
            s[0] += (dx / dist) * spd
            s[1] += (dy / dist) * spd
            if not (0 <= s[0] <= w and 0 <= s[1] <= h):
                s[0] = random.randint(cx - 20, cx + 20)
                s[1] = random.randint(cy - 20, cy + 20)
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = theme()
        w, h = self.width(), self.height()
        cx, cy = w // 2, h // 2
        p.fillRect(0, 0, w, h, QColor(0, 0, 0, 80))

        for s in self._stars:
            alpha = min(255, int(100 + self.current_speed * 10))
            col = t.primary
            radius = s[3]
            dx, dy = s[0] - cx, s[1] - cy
            dist = math.hypot(dx, dy) or 1

            if self.current_speed > 1:
                p.setPen(QPen(QColor(col.red(), col.green(), col.blue(), alpha), radius))
                p.drawLine(
                    int(s[0]), int(s[1]),
                    int(s[0] - (dx / dist) * 5), int(s[1] - (dy / dist) * 5),
                )
            else:
                p.setBrush(QColor(col.red(), col.green(), col.blue(), alpha))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(int(s[0]), int(s[1]), radius, radius)

        p.setPen(t.text)
        p.setFont(_mono_font(7))
        p.drawText(5, h - 5, "NET_FLUX")


# ---------------------------------------------------------------------------
# Satellite pop-out window
# ---------------------------------------------------------------------------

class SatelliteWindow(DraggableMixin, QWidget):
    dock_requested = pyqtSignal()

    def __init__(self, content: QWidget) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.resize(400, 400)

        outer = QVBoxLayout()
        outer.setContentsMargins(0, 0, 0, 0)

        self.container = GlassPanelContainer()
        inner = QVBoxLayout(self.container)
        inner.setContentsMargins(10, 30, 10, 10)
        inner.addWidget(content)

        self._close_btn = QPushButton("✕", self.container)
        self._close_btn.setGeometry(370, 5, 25, 20)
        self._close_btn.setStyleSheet(
            "color:#ff5555; background:transparent; font-weight:bold;"
        )
        self._close_btn.clicked.connect(self.close)

        grip = RetroGrip(self.container)
        inner.addWidget(grip, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)

        outer.addWidget(self.container)
        self.setLayout(outer)

    def resizeEvent(self, event) -> None:
        self._close_btn.move(self.width() - 30, 5)
        super().resizeEvent(event)

    def closeEvent(self, event) -> None:
        self.dock_requested.emit()
        event.accept()


# ---------------------------------------------------------------------------
# Main HUD window
# ---------------------------------------------------------------------------

class GlassMonitorHUD(DraggableMixin, QWidget):

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(350, 480)
        self._satellite_win: Optional[SatelliteWindow] = None
        self._user_locked_theme: bool = False  # True when user has manually chosen a theme

        self._gpu_worker = GPUWorker()
        self._gpu_worker.result.connect(self._on_gpu_result)

        self._init_ui()

        self._data_timer = QTimer(self)
        self._data_timer.timeout.connect(self._tick_data)
        self._data_timer.start(1000)

        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._tick_anim)
        self._anim_timer.start(30)

    def _init_ui(self) -> None:
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        icon_path = resource_path(ICON_FILE)
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))

        main = QVBoxLayout()
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)

        self._title_bar = SleekTitleBar(self)

        content = GlassPanelContainer()
        self._grid = QGridLayout(content)
        self._grid.setContentsMargins(15, 15, 15, 15)

        # Left column – stat bars + disk dial
        self.cpu_bar = SciFiBar("CPU_0")
        self.mem_bar = SciFiBar("RAM_0")
        self.gpu_bar = SciFiBar("GPU_0", "°C")
        self.disk_dial = SciFiDial()

        self._grid.addWidget(self.cpu_bar, 0, 0)
        self._grid.addWidget(self.mem_bar, 1, 0)
        self._grid.addWidget(self.gpu_bar, 2, 0)
        self._grid.addWidget(self.disk_dial, 3, 0, Qt.AlignmentFlag.AlignCenter)

        # Centre column – node map
        self.node_map = NodeMap()
        self.node_map.pop_out_requested.connect(self._deploy_satellite)
        self.node_map.node_selected.connect(lambda d: self.net_intel.set_target(d))
        self._grid.addWidget(self.node_map, 0, 1, 4, 1)

        self._placeholder = QLabel("SENSOR\nDEPLOYED")
        self._placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._placeholder.setStyleSheet(
            "color:rgba(255,255,255,50); font-family:'Courier New';"
            "font-weight:bold; border:1px dashed rgba(255,255,255,30);"
        )

        # Right column – network intel + hex rain
        self.net_intel = NetworkIntel()
        self.hex_rain = HexRain()
        self._grid.addWidget(self.net_intel, 0, 2)
        self._grid.addWidget(self.hex_rain, 1, 2, 3, 1)

        # Bottom row – warp drive + grip
        self.warp_drive = WarpDrive()
        self._grid.addWidget(self.warp_drive, 4, 0, 1, 3)

        grip = RetroGrip(content)
        self._grid.addWidget(
            grip, 4, 2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom
        )

        main.addWidget(self._title_bar)
        main.addWidget(content)
        self.setLayout(main)

    # ------------------------------------------------------------------
    # Satellite pop-out
    # ------------------------------------------------------------------

    def _deploy_satellite(self) -> None:
        self._grid.removeWidget(self.node_map)
        self.node_map.setParent(None)
        self._grid.addWidget(self._placeholder, 0, 1, 4, 1)
        self._placeholder.show()

        self._satellite_win = SatelliteWindow(self.node_map)
        self._satellite_win.dock_requested.connect(self._retract_satellite)
        self._satellite_win.show()
        self.node_map.pop_btn.hide()

    def _retract_satellite(self) -> None:
        if not self._satellite_win:
            return
        self._satellite_win.close()
        self._satellite_win = None
        self._placeholder.hide()
        self._grid.removeWidget(self._placeholder)
        self.node_map.setParent(self)
        self._grid.addWidget(self.node_map, 0, 1, 4, 1)
        self.node_map.pop_btn.show()

    # ------------------------------------------------------------------
    # Log export
    # ------------------------------------------------------------------

    def export_logs(self) -> None:
        try:
            with open(_CYBER_LOG, "a", encoding="utf-8") as f:
                f.write(
                    f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                    f"CPU: {self.cpu_bar.value:.1f}% | "
                    f"RAM: {self.mem_bar.value:.1f}% | "
                    f"IP: {self.net_intel.local_ip}\n"
                )
        except OSError as exc:
            log.error("export_logs: %s", exc)

    # ------------------------------------------------------------------
    # Timer callbacks
    # ------------------------------------------------------------------

    def _tick_anim(self) -> None:
        self.node_map.animate()
        self.hex_rain.animate()
        self.warp_drive.animate()
        self.cpu_bar.animate()
        self.mem_bar.animate()
        self.gpu_bar.animate()

    def _tick_data(self) -> None:
        try:
            cpu = psutil.cpu_percent()
            mem = psutil.virtual_memory().percent
            disk = psutil.disk_usage("/").percent

            self.cpu_bar.update_target(cpu)
            self.mem_bar.update_target(mem)
            self.disk_dial.set_value(int(disk))

            # Auto-switch between BLUE and RED based on load,
            # but only if the user hasn't manually locked a theme via the THEME button.
            if not self._user_locked_theme:
                new_theme = "RED" if (cpu > 90 or mem > 90) else "BLUE"
                if new_theme != theme().name:
                    set_theme(new_theme)
                    for widget in self.findChildren(QWidget):
                        widget.update()
                    self.update()

            self.net_intel.refresh()
            self.node_map.update_data()
            self.warp_drive.update_data()
            self.hex_rain.update_data(self.warp_drive.current_speed * 10)

            if not self._gpu_worker.isRunning():
                self._gpu_worker.start()

        except Exception as exc:
            log.error("_tick_data: %s", exc)

    def _on_gpu_result(self, val: int) -> None:
        self.gpu_bar.update_target(val)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _set_app_id() -> None:
    """Set Windows taskbar app ID (harmless no-op on other platforms)."""
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "cyberops.command.center.2"
        )
    except AttributeError:
        pass


if __name__ == "__main__":
    _set_app_id()
    app = QApplication(sys.argv)
    window = GlassMonitorHUD()
    window.resize(700, 480)
    window.show()
    sys.exit(app.exec())