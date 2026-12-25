"""Main window — G-Helper's Settings form, adapted to the Z13 on SteamOS.

A single stacked column (docs/ROADMAP.md §5): Performance Mode (Silent /
Balanced / Turbo / Fans + Power tiles + the profile dropdown), Keyboard &
Rear Light, Screen Brightness, Battery Charge Limit, Run on Startup, Version,
and a footer with Updates / Quit. Live sensors sit right-aligned in the panel title rows, as in
G-Helper. The Fans + Power window (fans_window.py) opens to the left.

Profiles (profiles.py) replace the old Boondock button: Boondock is now a
profile whose hooks run the boondock script.
"""

import logging
import os
import subprocess
import sys
import threading
import time

from PyQt6.QtWidgets import (
    QStyle, QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QSlider, QStatusBar, QSystemTrayIcon, QMenu, QMessageBox, QScrollArea,
)
from PyQt6.QtCore import QEvent, QSize, QTimer, Qt, pyqtSlot, pyqtSignal
from PyQt6.QtDBus import QDBusConnection
from PyQt6.QtGui import QFont, QIcon, QPainter, QPixmap, QAction, QActionGroup

from hardware_controller import HardwareController
from sensor_reader import SensorReader
import battery_readout
from telemetry_history import TelemetryHistory
from config_manager import ConfigManager
import app_log
import epp
import host
import install_record
import max_fans_state
import platform_support
import post_update_view
import profiles
import timeline
import update_watch
import hw_signals
from fan_watchdog import FanTrace, FanWatchdog, FanWatchdogRunner
from display_modes import RefreshControl
from screen_brightness import ScreenBrightness, MIN_PERCENT
from apply_worker import ApplyWorker
import state_authority as authority
import state_events
from profile_control import ProfileControl
from fans_window import FansWindow
from compute_dialog import ComputeDialog
from updates_dialog import UpdatesDialog, UpdateCheckThread, PostUpdateThread
from timeline_dialog import TimelineDialog
import design_tokens
import theme
from theme import (ModeTile, Panel, StatTile, CheckBox, ComboBox, card, divider, pill, set_tone, qcolor,
                   ECO, STANDARD, TURBO, CUSTOM, ACCENT_FOR_BASE, SIZE, SPACE, TOUCH_TARGET_MIN)
from evdev_listener import (find_side_button_device, EvdevListener, GestureDetector,
                           gesture_for_app)
from versions import APP_VERSION

_INPUTPLUMBER_SERVICE      = "org.shadowblip.InputPlumber"
_INPUTPLUMBER_IFACE        = "org.shadowblip.Input.DBusDevice"
_COMPOSITE_DEV_PATH        = "/org/shadowblip/InputPlumber/CompositeDevice0"
_COMPOSITE_DEV_IFACE       = "org.shadowblip.Input.CompositeDevice"
# Empirically determined event name emitted by the Z13 InputPlumber profile
# when the Armoury Crate side button is pressed (legacy fallback path only).
_QUICK_ACCESS_EVENT        = "ui_quick"
_INTERCEPT_MODE_ALL        = 2
_INTERCEPT_MODE_NONE       = 0
_TARGET_DEVICES_WITH_DBUS  = ["xbox-elite", "touchpad", "keyboard", "dbus"]

# Built-in tiles: (profile name, accent, icon) — G-Helper's performance presets.
_TILES = [("Silent", ECO, "leaf"), ("Balanced", STANDARD, "balance"),
          ("Turbo", TURBO, "bolt")]
_BRIGHTNESS = [("Off", "off"), ("Low", "low"), ("Medium", "medium"), ("High", "high")]
_LIGHT_TARGETS = [("Both", ("keyboard", "lightbar")), ("Keyboard", ("keyboard",)), ("Rear light", ("lightbar",))]
_LIGHT_MODES = [("Unchanged", None), ("Static", "static"), ("Breathe", "breathe"),
                ("Cycle", "cycle"), ("Rainbow", "rainbow"), ("Strobe", "strobe")]
_LIGHT_COLORS = [(name.title(), name) for name in profiles.LIGHTING_COLORS]

# Unique marker on the host-side side-button reader's argv, so we can reap stale
# ones (flatpak-spawn --host children are NOT reliably killed when the app dies).
_SIDE_BUTTON_READER_TAG = "z13-side-button-reader"
# pkill pattern: matches ONLY the reader's full invocation. The bracketed last
# char keeps the regex from matching its own invoker.
_SIDE_BUTTON_READER_MATCH = "emit " + _SIDE_BUTTON_READER_TAG[:-1] + "[" + _SIDE_BUTTON_READER_TAG[-1] + "]"

_CONFIG_PATH = os.path.expanduser("~/.config/z13-helper/config.json")
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ICON_PATH    = os.path.join(_PROJECT_ROOT, "assets", "icon.svg")
_SERVICE = "z13-helper.service"

TICK_VISIBLE_MS, TICK_HIDDEN_MS = 2000, 6000     # G-Helper: 2 s shown, 6 s hidden
UPDATE_CHECK_MS = 24 * 3600 * 1000
CAPABILITY_REPROBE_S = 30       # re-read platform capabilities this often (#22)
SCREEN_WRITE_MS = 40            # coalesce slider steps into one backlight write
SCREEN_FOLLOW_GRACE_S = 1.5     # after our own write, don't snap the slider back to a stale read


class _ColumnScroll(QScrollArea):
    """Vertical-only scroll area that reports its column's live size hints (#235).

    A plain QScrollArea's hints are small, so the window would open small and could be
    resized narrower than the column (the horizontal bar is off, so the right side clipped).
    These hints follow the column as its text changes; only the height may drop below
    the column's minimum, and then the column scrolls instead of squeezing.
    """

    def __init__(self, column, parent=None):
        super().__init__(parent)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWidget(column)
        column.installEventFilter(self)

    def _extra_w(self):
        return self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent) + 2 * self.frameWidth()

    def sizeHint(self):
        hint = self.widget().sizeHint()
        return QSize(hint.width() + self._extra_w(), hint.height() + 2 * self.frameWidth())

    def minimumSizeHint(self):
        return QSize(self.widget().minimumSizeHint().width() + self._extra_w(), 0)

    def eventFilter(self, obj, event):
        if obj is self.widget() and event.type() == QEvent.Type.LayoutRequest:
            self.updateGeometry()      # the column's hints changed: let the window re-read ours
        return super().eventFilter(obj, event)


class DashboardUI(QMainWindow):
    sideButtonPressed = pyqtSignal()
    sideButtonCycle = pyqtSignal()    # triple press in Desktop Mode: next profile (#131)
    # From app_log listeners, which run on whatever thread logged / crashed.
    _errorLogged = pyqtSignal()
    _crashReported = pyqtSignal(str, str)
    _refreshChoices = pyqtSignal(object)  # [(Hz, Mode)] from the panel
    _refreshDone = pyqtSignal(bool, str)

    def __init__(self, controller: HardwareController, sensors: SensorReader, config: ConfigManager):
        super().__init__()
        self.controller = controller
        self.sensors = sensors
        self.config = config
        self.history = TelemetryHistory()     # last hour, memory only (#31)
        max_fans_state.migrate_legacy(config)

        self.setWindowTitle("Z13-Helper")
        self.setMinimumHeight(SIZE["window_min_h"])
        # Dark or light from the design tokens: the system's choice unless View → Theme says otherwise.
        theme.apply(QApplication.instance(), config.get("theme", design_tokens.DEFAULT_CHOICE))
        # Keep the title row readable while allowing compact screens to scroll.
        self._app_icon = self._make_app_icon()
        self.setWindowIcon(self._app_icon)
        QApplication.instance().setWindowIcon(self._app_icon)

        self.worker = ApplyWorker(self)
        self.control = ProfileControl(controller, self.worker, self)
        self.control.message.connect(self._on_control_message)
        self.control.writes_allowed = lambda: bool(self._support and self._support["supported"])
        self._log_dialog = None
        self._errors_unseen = 0
        self._last_crash_notice = 0.0
        self.control.changed.connect(self._refresh_profile_ui)
        # Not while an apply is queued or running: a profile write in progress drops
        # the curve for a moment, and the watchdog would race the worker with its
        # own profile + curve writes.
        self._sensors = sensors
        self._fan_watchdog = FanWatchdog(sensors, controller,
                                         max_fans_on=max_fans_state.is_enabled,
                                         suspended=max_fans_state.is_suspended,
                                         may_act=lambda: not self.control._pending
                                         and self.control.writes_allowed(),
                                         active_tdp=lambda: self.control.active().get("tdp"),
                                         trace=self._make_fan_trace())
        self._fan_runner = FanWatchdogRunner(self._fan_watchdog, self.worker.submit)
        self.worker.done.connect(self._on_fan_recovery_done)
        self._fans_window = None
        self._updates_dialog = None
        self._update_thread = None
        self._new_updates = []
        self.screen = ScreenBrightness(QDBusConnection.sessionBus())
        self._screen_last_write = 0.0
        self._signals_active = {}
        self._signals_shown = None
        self._signals_shown_at = {}
        self._signals_last_write = None
        self._signals_pending = None
        self._signals_failures = 0
        self._signals_retry_at = None
        self._signals_timer = QTimer(self)
        self._signals_timer.setInterval(250)
        self._signals_timer.timeout.connect(self._tick_hardware_signals)
        self.worker.done.connect(self._on_hardware_signal_source_done)

        self._build_menu_bar()
        self._build_ui()
        self._signals_timer.start()
        self._setup_tray()
        self._refresh_profile_ui()
        self._load_initial_state()
        self.control.toggle_window.connect(self._toggle_window)
        self.control.start_events()
        QApplication.instance().aboutToQuit.connect(self.control.close_events)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(TICK_HIDDEN_MS)
        self._tick()

        QTimer.singleShot(8000, lambda: self._check_updates(force=False))
        QTimer.singleShot(12000, self._check_post_update)
        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(lambda: self._check_updates(force=False))
        self._update_timer.start(UPDATE_CHECK_MS)

        self._intercept_mode_set = False
        self._target_devices_set = False
        self._host_reader_proc = None
        self._evdev_listener = None
        self.sideButtonPressed.connect(self._toggle_window)
        self.sideButtonCycle.connect(self.cycle_profile)
        self._start_side_button_listener()

        # Error log: badge on errors, notice on crashes (app_log.py).
        self._errorLogged.connect(self._on_error_logged)
        self._crashReported.connect(self._on_crash_reported)
        if app_log.ring() is not None:
            app_log.ring().add_listener(
                lambda item: self._errorLogged.emit() if item[0] >= logging.ERROR else None)
            errors = sum(1 for lv, _c, _t in list(app_log.ring().records) if lv >= logging.ERROR)
            if errors:
                QTimer.singleShot(0, lambda: self._bump_error_badge(errors))
        app_log.on_crash(lambda path, summary: self._crashReported.emit(path or "", summary))
        if app_log.previous_fatal():
            QTimer.singleShot(4000, lambda: self._notify_crash(
                "Z13-Helper crashed last time. The report is in Help → Error log."))

    # ------------------------------------------------------------------
    # Icon, menu bar, tray
    # ------------------------------------------------------------------

    def _make_app_icon(self) -> QIcon:
        if os.path.isfile(_ICON_PATH):
            icon = QIcon(_ICON_PATH)
            if not icon.isNull():
                return icon
        px = QPixmap(64, 64)
        px.fill(Qt.GlobalColor.transparent)
        p = QPainter(px)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(qcolor("brand_surface"))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(0, 0, 64, 64, 12, 12)
        p.setPen(qcolor("brand_mark"))
        p.setFont(QFont("DejaVu Sans", 36, QFont.Weight.Black))
        p.drawText(px.rect(), Qt.AlignmentFlag.AlignCenter, "Z")
        p.end()
        return QIcon(px)

    def _build_menu_bar(self):
        mb = self.menuBar()
        file_menu = mb.addMenu("&File")
        fans = QAction("Fans + Power…", self)
        fans.setShortcut("Ctrl+F")
        fans.triggered.connect(self._toggle_fans_window)
        file_menu.addAction(fans)
        upd = QAction("Updates…", self)
        upd.triggered.connect(self._open_updates)
        file_menu.addAction(upd)
        timeline_action = QAction("Machine timeline…", self)
        timeline_action.triggered.connect(self._open_timeline)
        file_menu.addAction(timeline_action)
        mem = QAction("Memory and compute…", self)
        mem.triggered.connect(self._open_compute)
        file_menu.addAction(mem)
        file_menu.addSeparator()
        hide = QAction("Hide to Tray", self)
        hide.setShortcut("Ctrl+H")
        hide.triggered.connect(self.hide)
        file_menu.addAction(hide)
        quit_action = QAction("&Quit", self)
        quit_action.setShortcut("Ctrl+Q")
        quit_action.triggered.connect(self._user_quit)
        file_menu.addAction(quit_action)
        view_menu = mb.addMenu("&View")
        theme_menu = view_menu.addMenu("Theme")
        self._theme_actions = QActionGroup(self)
        for choice, label in (("system", "Follow System"), ("dark", "Dark"), ("light", "Light")):
            act = QAction(label, self)
            act.setCheckable(True)
            act.setChecked(choice == theme.choice())
            act.triggered.connect(lambda _checked, c=choice: self._set_theme(c))
            self._theme_actions.addAction(act)
            theme_menu.addAction(act)
        help_menu = mb.addMenu("&Help")
        err_log = QAction("Error log…", self)
        err_log.setShortcut("Ctrl+L")
        err_log.triggered.connect(lambda: self._open_error_log())
        help_menu.addAction(err_log)
        help_menu.addSeparator()
        about = QAction("About Z13-Helper", self)
        about.triggered.connect(self._show_about)
        help_menu.addAction(about)

    def _set_theme(self, choice):
        """View → Theme: "system" follows the desktop; "dark"/"light" pin one. Remembered in config.json."""
        self.config.set("theme", choice)
        theme.apply(QApplication.instance(), choice)

    def _show_about(self):
        QMessageBox.about(
            self, "About Z13-Helper",
            f"<h3>Z13-Helper {APP_VERSION}</h3>"
            "<p>Hardware control for the ASUS ROG Flow Z13 (2025) on SteamOS.</p>"
            "<p>Layout after G-Helper (seerge/g-helper). Backend: <code>z13ctl</code>.</p>"
            "<p>Profiles bundle platform profile, power limits, fan curve, lighting and "
            "battery limit; the Fans + Power window edits them.</p>")

    def _setup_tray(self):
        self._tray = None
        self._tray_profile_actions = {}
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self._tray = QSystemTrayIcon(self._app_icon, self)
        self._tray.setToolTip("Z13-Helper")
        self._tray_menu = QMenu()
        self._rebuild_tray_menu()
        self._tray.setContextMenu(self._tray_menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

    def _on_control_message(self, message):
        self.status_bar.showMessage(message, 8000)
        if message.startswith("z13ctl write timed out after ") and self._tray is not None:
            self._tray.showMessage("Z13-Helper", message,
                                   QSystemTrayIcon.MessageIcon.Warning, 8000)

    def _rebuild_tray_menu(self):
        m = self._tray_menu
        m.clear()
        self._tray_profile_actions = {}
        show = m.addAction("Show / Hide")
        show.triggered.connect(self._toggle_window)
        m.addSeparator()
        hdr = m.addAction("Performance Mode")
        hdr.setEnabled(False)
        active = self.control.active_name()
        for name in self.control.names():
            a = m.addAction(name)
            a.setCheckable(True)
            a.setChecked(name == active)
            a.triggered.connect(lambda checked, n=name: self.control.switch(n))
            self._tray_profile_actions[name] = a
        m.addSeparator()
        fans = m.addAction("Fans + Power…")
        fans.triggered.connect(self._toggle_fans_window)
        pu = getattr(self, "_post_update_text", None)
        if pu:
            m.addSeparator()
            act = m.addAction(pu + "…")
            act.triggered.connect(self._open_updates)   # the Updates dialog has the After SteamOS update tab
        m.addSeparator()
        q = m.addAction("Quit")
        q.triggered.connect(self._user_quit)

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._toggle_window()

    def cycle_profile(self):
        """Side-button triple press / `cycle` command: switch to the next profile. The apply
        raises PROFILE_CHANGED through the normal hardware-signal wiring (#130)."""
        name = self.control.cycle()
        if name:
            self.status_bar.showMessage(f"Side button: next profile, {name}", 5000)

    def _toggle_window(self):
        if self.isVisible():
            self.hide()
        else:
            self.show()
            self.raise_()
            self.activateWindow()

    def showEvent(self, ev):
        super().showEvent(ev)
        self.timer.setInterval(TICK_VISIBLE_MS)
        self._sync_screen_brightness()

    def hideEvent(self, ev):
        super().hideEvent(ev)
        self.timer.setInterval(TICK_HIDDEN_MS)
        if self._fans_window is not None:
            self._fans_window.hide()

    def closeEvent(self, event):
        if self._tray is not None:
            event.ignore()
            self.hide()
            self._tray.showMessage("Z13-Helper",
                                   "Running in the system tray. Press the side button or click the tray icon to reopen.",
                                   QSystemTrayIcon.MessageIcon.Information, 2000)
        else:
            event.accept()
            self._user_quit()

    def _user_quit(self):
        """A Quit the user chose: leave the marker that keeps the Decky plugin's
        desktop-app check from starting the app again (single_instance.py)."""
        import single_instance
        single_instance.mark_user_quit()
        QApplication.quit()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Ready")
        # Errors since the Error log was last opened; hidden at zero.
        self.error_badge = QPushButton("")
        self.error_badge.setObjectName("errorBadge")
        self.error_badge.setFlat(True)
        self.error_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.error_badge.setToolTip("Errors were logged. Click for the Error log (Help → Error log).")
        self.error_badge.clicked.connect(lambda: self._open_error_log())
        self.error_badge.hide()
        self.status_bar.addPermanentWidget(self.error_badge)

        root = QWidget()
        root.setObjectName("root")
        self.scroll_area = _ColumnScroll(root)
        self.scroll_area.setObjectName("dashboardScrollArea")
        self.setCentralWidget(self.scroll_area)
        col = QVBoxLayout(root)
        col.setContentsMargins(SPACE["md"], SPACE["sm"], SPACE["md"], SPACE["xs"])
        col.setSpacing(SPACE["sm"])

        # 1. Status: the four live readings, one glance
        self.stat_cpu = StatTile("CPU")
        self.stat_gpu = StatTile("GPU")
        self.stat_fans = StatTile("Fans, RPM")
        self.stat_batt = StatTile("Battery")
        self.power_label = self.stat_batt.note        # "On battery · 14.2 W" / "On AC · charging"
        self.status_card = card(self.stat_cpu, divider(vertical=True), self.stat_gpu, divider(vertical=True),
                                self.stat_fans, divider(vertical=True), self.stat_batt, horizontal=True)
        col.addWidget(self.status_card)

        # 2. Performance Mode
        self.perf = Panel("Performance Mode")
        self.maxfans_pill = pill("MAX FANS", orange=True)
        self.maxfans_pill.setToolTip("Both fans at 100%. Off restores the profile's curve.")
        self.maxfans_pill.clicked.connect(self._toggle_max_fans)
        self.maxfans_pill.setMinimumHeight(TOUCH_TARGET_MIN)
        tiles = QHBoxLayout()
        tiles.setSpacing(SPACE["sm"])
        self._tiles = {}
        for name, accent, icon in _TILES:
            t = ModeTile(name, accent, icon=icon)
            t.clicked.connect(lambda checked, n=name: self._tile_clicked(n))
            tiles.addWidget(t)
            self._tiles[name] = t
        self.fans_tile = ModeTile("Fans + Power", CUSTOM, secondary=True, icon="fan")
        self.fans_tile.clicked.connect(self._fans_tile_clicked)
        tiles.addWidget(self.fans_tile)
        self.perf.body.addLayout(tiles)
        prow = QHBoxLayout()
        prow.setSpacing(SPACE["sm"])
        prow.addWidget(self._row_label("Profile"))
        self.profile_combo = ComboBox()
        self.profile_combo.currentTextChanged.connect(self._combo_changed)
        prow.addWidget(self.profile_combo, 1)
        prow.addWidget(self.maxfans_pill)
        self.perf.body.addLayout(prow)
        self._build_epp_ui()
        self._epp_label.setMinimumWidth(SIZE["row_label_w"] - 24)      # lines up with "Profile" above
        col.addWidget(self.perf)

        # 3. Keyboard & Rear Light
        self.light = Panel("Keyboard & Rear Light")
        self.signals_enabled = CheckBox("Lightbar signals")
        self.signals_enabled.setToolTip("Use the rear light for app notifications")
        self.signals_enabled.setChecked(self.config.get("hardware_signals_enabled", True) is not False)
        self.signals_enabled.toggled.connect(self._set_hardware_signals_enabled)
        self.light.add_head_widget(self.signals_enabled)
        self.light_target = ComboBox()
        for label, _devs in _LIGHT_TARGETS:
            self.light_target.addItem(label)
        self.light_target.setFixedWidth(120)
        self.light.add_head_widget(self.light_target)
        self._lighting_syncing = False
        self._lighting_combos = {}
        for device, label in (("lightbar", "Rear Light"), ("keyboard", "Laptop Keyboard")):
            lrow = QHBoxLayout()
            lrow.setSpacing(SPACE["sm"])
            lrow.addWidget(self._row_label(label))
            mode_combo = ComboBox()
            for text, value in _LIGHT_MODES:
                mode_combo.addItem(text, value)
            color_combo = ComboBox()
            for text, value in _LIGHT_COLORS:
                color_combo.addItem(text, value)
            mode_combo.currentIndexChanged.connect(
                lambda _index, dev=device: self._lighting_changed(dev))
            color_combo.currentIndexChanged.connect(
                lambda _index, dev=device: self._lighting_changed(dev))
            lrow.addWidget(mode_combo, 3)
            lrow.addWidget(color_combo, 2)
            self.light.body.addLayout(lrow)
            self._lighting_combos[device] = (mode_combo, color_combo)
        brow = QHBoxLayout()
        brow.setSpacing(SPACE["sm"])
        self.light_target.currentIndexChanged.connect(lambda _index: self._refresh_profile_ui())
        self._bright_tiles = {}
        for label, level in _BRIGHTNESS:
            t = ModeTile(label, STANDARD, height=TOUCH_TARGET_MIN + 16)
            t.clicked.connect(lambda checked, lv=level, lb=label: self._change_brightness(lv, lb))
            brow.addWidget(t)
            self._bright_tiles[level] = t
        self.light.body.addLayout(brow)
        col.addWidget(self.light)

        # 4. Screen and battery: one card, one setting per line (label · control · value)
        # Screen Brightness is the display backlight; Keyboard & Rear Light is the card above.
        self.screen_panel = Panel("Screen Brightness", inline=True)
        self.screen_panel.value.setText("--%")
        self.screen_slider = QSlider(Qt.Orientation.Horizontal)
        self.screen_slider.setRange(MIN_PERCENT, 100)
        self.screen_slider.setSingleStep(1)
        self.screen_slider.setPageStep(10)
        self.screen_slider.valueChanged.connect(self._screen_slider_moved)
        self._screen_write_timer = QTimer(self)
        self._screen_write_timer.setSingleShot(True)
        self._screen_write_timer.setInterval(SCREEN_WRITE_MS)
        self._screen_write_timer.timeout.connect(self._apply_screen_brightness)
        self.screen_panel.body.addWidget(self.screen_slider)
        if not self.screen.available():
            self.screen_slider.setEnabled(False)
            self.screen_panel.right.setText("no backlight control found")

        # Screen refresh: only the rates the panel advertises (display_modes.py)
        self._refresh_ctl = RefreshControl()
        self.refresh_panel = Panel("Screen Refresh", inline=True)
        rrow = QHBoxLayout()
        rrow.setSpacing(SPACE["sm"])
        self.refresh_combo = ComboBox()
        self.refresh_combo.setEnabled(False)
        self.refresh_combo.activated.connect(self._refresh_picked)
        self.refresh_back = QPushButton("Back")
        self.refresh_back.setToolTip("Return to the refresh rate before the last change")
        self.refresh_back.setEnabled(False)
        self.refresh_back.clicked.connect(self._refresh_back)
        rrow.addWidget(self.refresh_combo, 1)
        rrow.addWidget(self.refresh_back)
        self.refresh_panel.body.addLayout(rrow)
        self.refresh_panel.value.hide()
        self._refreshChoices.connect(self._fill_refresh_choices)
        self._refreshDone.connect(self._refresh_finished)

        # Battery Charge Limit
        self.batt = Panel("Battery Charge Limit", inline=True)
        self.batt.value.setText("--%")
        srow = QHBoxLayout()
        srow.setSpacing(SPACE["sm"])
        self.battery_slider = QSlider(Qt.Orientation.Horizontal)
        self.battery_slider.setRange(40, 100)
        self.battery_slider.setSingleStep(5)
        self.battery_slider.valueChanged.connect(lambda v: self.batt.value.setText(f"{v}%"))
        self.battery_slider.sliderReleased.connect(self._apply_battery_limit)
        srow.addWidget(self.battery_slider, 1)
        self.batt_100 = pill("100%")
        self.batt_100.clicked.connect(self._battery_100)
        srow.addWidget(self.batt_100)
        self.batt.body.addLayout(srow)
        self.batt_readout = QLabel("")  # live rate + ETA to the limit (#228)
        self.batt_readout.setObjectName("dim")
        self._batt_smoother = battery_readout.RateSmoother()
        self.batt.body.addWidget(self.batt_readout)
        self._batt_sep = self._sep()      # hidden with the battery line (_apply_capabilities)
        col.addWidget(card(self.screen_panel, self._sep(), self.refresh_panel, self._batt_sep, self.batt))
        self._support = None
        self._support_probed = 0.0
        self.reprobe_capabilities()

        # 5. Run on Startup · version and side button status · Updates · Quit
        foot = QHBoxLayout()
        foot.setContentsMargins(SPACE["xs"], 0, 0, 0)
        foot.setSpacing(SPACE["md"])
        self.startup = CheckBox("Run on Startup")
        self.startup.setToolTip("Enable the resident z13-helper user service (tray + side button).")
        self.startup.toggled.connect(self._toggle_startup)
        foot.addWidget(self.startup)
        foot.addStretch(1)
        notes = QVBoxLayout()
        notes.setSpacing(0)
        self.version_label = QLabel(f"Version: {APP_VERSION}")
        self.version_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.version_label.mousePressEvent = lambda _e: self._open_updates()
        self.button_label = QLabel("")
        for label in (self.version_label, self.button_label):
            label.setObjectName("tip")
            label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            notes.addWidget(label)
        foot.addLayout(notes)
        self.btn_updates = QPushButton("Updates")
        self.btn_updates.clicked.connect(self._open_updates)
        self.btn_quit = QPushButton("Quit")
        self.btn_quit.clicked.connect(self._user_quit)
        buttons = QHBoxLayout()
        buttons.setSpacing(SPACE["sm"])
        buttons.addWidget(self.btn_updates)
        buttons.addWidget(self.btn_quit)
        foot.addLayout(buttons)
        col.addLayout(foot)
        col.addStretch(1)
        self._fit_to_column()

    def _fit_to_column(self):
        """Open at the column's natural size, clamped to the screen (#235).

        Without an explicit size Qt caps a new window at 2/3 of the screen, which on the
        Z13's 1280x800 logical screen would open the dashboard short and scrolled.
        """
        self.scroll_area.widget().layout().activate()
        size = self.sizeHint()
        screen = QApplication.primaryScreen()   # (self.screen is the ScreenBrightness control)
        if screen is not None:
            size = size.boundedTo(screen.availableGeometry().size())
        self.resize(size)

    @staticmethod
    def _sep():
        return divider()

    @staticmethod
    def _row_label(text):
        """The label of one line in a card; one shared width so the controls line up."""
        label = QLabel(text)
        label.setMinimumWidth(SIZE["row_label_w"] - 24)
        return label

    def _load_initial_state(self):
        # #22: the charge limit is read through z13ctl only on a supported machine that has one.
        try:
            support = self._support
            if (support and support["supported"]
                    and support["capabilities"]["battery_limit"]["available"]):
                limit = self.controller.get_battery_limit()
                if limit is not None:
                    self.battery_slider.setValue(limit)
        except Exception:
            pass
        # config.json is migration input only: seed the active profile from an
        # old limit once, then every change lives in the profile store.
        # The key is consumed on first sight, so a profile that has no limit on
        # purpose (Boondock) is not given the old one on every later launch.
        legacy = self.config.get("battery_limit")
        if legacy is not None:
            self.config.remove("battery_limit")
            active = self.control.active()
            if isinstance(legacy, int) and active.get("battery_limit") is None:
                self.control.save(dict(active, battery_limit=legacy), "battery_limit")
        self.batt_100.setChecked(self.battery_slider.value() == 100)
        self._highlight_brightness(self.config.get("brightness", "medium"))
        self._sync_screen_brightness(force=True)
        self._load_refresh_choices()
        rc, out, _ = host.run(["systemctl", "--user", "is-enabled", _SERVICE], timeout=10)
        self.startup.blockSignals(True)
        self.startup.setChecked(rc == 0 and out.strip() == "enabled")
        self.startup.blockSignals(False)

    # ------------------------------------------------------------------
    # Platform capabilities (#22)
    # ------------------------------------------------------------------

    def reprobe_capabilities(self):
        """Read the capabilities again (sysfs only) and enable/disable the controls."""
        self._support_probed = time.monotonic()
        self._apply_capabilities(platform_support.detect())

    def _apply_capabilities(self, support):
        log = logging.getLogger("z13.platform")
        previous = self._support
        self._support = support
        ok = support["supported"]
        if previous is None or previous["supported"] != ok:
            if not ok:
                log.info("Unsupported machine, controls disabled: %s", support["reason"])
        # Profile, fan, lighting and brightness writes are Z13-only; on any other
        # machine none of them may be offered or issued.
        caps = support["capabilities"]

        def usable(*names):
            return ok and all(caps[n]["available"] for n in names)

        for w in self._tiles.values():
            w.setEnabled(usable("platform_profile"))
        self.profile_combo.setEnabled(usable("platform_profile"))
        self.fans_tile.setEnabled(usable("platform_profile") or usable("tdp")
                                  or usable("fan_curve") or usable("undervolt"))
        self.maxfans_pill.setEnabled(usable("fan_curve"))
        for w in (self.light_target, *self._bright_tiles.values(),
                  *(c for pair in self._lighting_combos.values() for c in pair)):
            w.setEnabled(usable("keyboard_backlight"))
        self._refresh_lighting_ui(self.control.shown())   # lighting combos follow keyboard_backlight and their mode
        if self._fans_window is not None:
            self._fans_window.apply_capabilities(support)
        if not ok:
            self.perf.setToolTip(support["reason"])
            self.light.setToolTip(support["reason"])
        else:
            self.perf.setToolTip("")
            self.light.setToolTip("")
        # Battery: no battery at all hides the controls; a missing threshold only disables them.
        cap = support["capabilities"]["battery_limit"]
        has_battery = support["battery_present"]
        for w in (self.batt, self._batt_sep):
            w.setVisible(has_battery)
        on = cap["available"]
        self.battery_slider.setEnabled(on)
        self.batt_100.setEnabled(on)
        self.batt.setToolTip("" if on else cap["reason"])
        if not on and (previous is None or previous["capabilities"]["battery_limit"]["available"]):
            log.info("Battery limit disabled: %s", cap["reason"])

    # ------------------------------------------------------------------
    # Profiles
    # ------------------------------------------------------------------

    def _build_epp_ui(self):
        row = QHBoxLayout()
        self._epp_label = QLabel("CPU Boost")
        row.addWidget(self._epp_label)
        self.epp_combo = ComboBox()
        epp.fill_combo(self.epp_combo, self.controller.get_epp_choices())
        self.epp_combo.currentIndexChanged.connect(self._on_epp)
        row.addWidget(self.epp_combo, 1)
        self.epp_now = QLabel("")
        self.epp_now.setObjectName("dim")
        row.addWidget(self.epp_now)
        self.perf.body.addLayout(row)

    def _refresh_epp_ui(self, profile):
        epp.show_profile_epp(self.epp_combo, profile)
        self.epp_now.setText(epp.now_text(self.controller.get_epp()))

    def _set_hardware_signals_enabled(self, enabled):
        self.config.set("hardware_signals_enabled", bool(enabled))
        # Run immediately so disabling a visible signal restores the saved lightbar mode.
        self._tick_hardware_signals()

    def _on_hardware_signal_source_done(self, label, result):
        if label == f"Lighting → {hw_signals.DEVICE}" or label == "Brightness":
            # The signal rate limit must see every lightbar write, not only signal writes.
            self._signals_last_write = time.monotonic()
            return
        if label == "Hardware signal lightbar":
            pending = self._signals_pending
            self._signals_pending = None
            if pending is None:
                return
            action, pattern, event, started = pending
            now = time.monotonic()
            # A failed write may still have reached the device: stamp it like a success
            # and back off, so a wedged lightbar is not retried every tick.
            self._signals_last_write = now
            if isinstance(result, Exception):
                self._signals_failures = getattr(self, "_signals_failures", 0) + 1
                self._signals_retry_at = now + hw_signals.failure_backoff(self._signals_failures)
                logging.getLogger("z13.signals").warning("Lightbar signal write failed: %s", result)
                return
            self._signals_failures = 0
            self._signals_retry_at = None
            if action == "play":
                self._signals_shown = pattern
                if event and hw_signals.signal_for(event).duration_s is not None:
                    self._signals_shown_at[event] = self._signals_last_write
            else:
                self._signals_shown = None
                if action == "clear":
                    self._signals_active.clear()
                    self._signals_shown_at.clear()
            return
        if (label.startswith("Profile → ") and isinstance(result, list) and result
                and all(isinstance(step, tuple) and len(step) >= 2 and step[1] is True
                        for step in result)):
            now = time.monotonic()
            self._signals_active[hw_signals.PROFILE_CHANGED] = now
            self._signals_shown_at.pop(hw_signals.PROFILE_CHANGED, None)
            self._signals_shown = None
            self._signals_last_write = now  # the profile apply itself may have written the lightbar
            self._tick_hardware_signals()

    def _tick_hardware_signals(self):
        """Play the highest-priority app signal and restore the active profile's lightbar."""
        if self._signals_pending is not None:
            return
        if not self.control.writes_allowed():
            return  # #22: no lightbar writes on an unsupported machine
        now = time.monotonic()
        retry_at = getattr(self, "_signals_retry_at", None)
        if retry_at is not None and now < retry_at:
            return
        profile = self.control.active()
        saved = (profile.get("lighting") or {}).get(hw_signals.DEVICE)
        restore = None
        if isinstance(saved, dict) and saved.get("mode") and saved.get("color"):
            brightness = profile.get("brightness") or self.config.get("brightness", "high")
            restore = hw_signals.Pattern(saved["mode"], saved["color"], brightness)
        enabled = self.config.get("hardware_signals_enabled", True) is not False
        action, pattern = hw_signals.next_action(
            self._signals_active, self._signals_shown, now=now,
            last_write=self._signals_last_write, enabled=enabled, restore=restore,
            shown_at=self._signals_shown_at)
        if action == "none":
            return
        chosen = pattern or restore
        if chosen is None:
            if action == "clear":
                self._signals_shown = None
                self._signals_active.clear()
                self._signals_shown_at.clear()
            return
        signal = hw_signals.active_signal(self._signals_active, now,
                                          shown_at=self._signals_shown_at)
        event = signal.event if action == "play" and signal else None
        self._signals_pending = (action, pattern, event, now)
        self.worker.submit("Hardware signal lightbar", lambda: self.controller.set_lighting(
            hw_signals.DEVICE, chosen.setting(), chosen.brightness))

    def _on_epp(self, _index):
        self.control.save(epp.profile_with_epp(self.control.shown(), self.epp_combo), "epp")

    def _refresh_profile_ui(self):
        state = self.control.backend_state
        if isinstance(state.get("battery_limit"), int) and not self.battery_slider.isSliderDown():
            self.battery_slider.blockSignals(True)
            self.battery_slider.setValue(state["battery_limit"])
            self.battery_slider.blockSignals(False)
            self.batt_100.setChecked(state["battery_limit"] == 100)
        devices = _LIGHT_TARGETS[self.light_target.currentIndex()][1]
        level = state_events.lighting_level(state, devices[0])
        if isinstance(level, int) and 0 <= level <= 3:
            self._highlight_brightness(("off", "low", "medium", "high")[level])
        active = self.control.shown()       # the clicked profile lights up at once
        name = active["name"]
        builtin = name in self._tiles
        live_base = profiles.normalize_platform_profile(self.sensors.get_platform_profile())
        self._live_base = live_base
        drifted = (not self.control.pending_name
                   and live_base in profiles.BASES
                   and live_base != active.get("base"))
        # Beside the title: "Balanced · custom curve · 20 W" (the profile, then what it overrides,
        # plus an explicit warning if the live firmware platform_profile drifted underneath).
        extras = ([] if builtin or not active.get("base") else [active["base"]])
        extras += (["custom curve"] if active.get("fan_curve") else []) + (
            [f"{active['tdp']['pl1']} W"] if active.get("tdp") else [])
        if drifted:
            extras.append(f"⚠ firmware: {live_base}")
        self.perf.value.setText(" · ".join([name] + extras))
        for n, t in self._tiles.items():
            t.setChecked(n == name and not drifted)
        self.fans_tile.setChecked(not builtin)
        self.fans_tile.setAccent(ACCENT_FOR_BASE.get(active.get("base"), STANDARD) if not builtin else CUSTOM)
        names = self.control.names()
        self.profile_combo.blockSignals(True)
        if [self.profile_combo.itemText(i) for i in range(self.profile_combo.count())] != names:
            self.profile_combo.clear()
            self.profile_combo.addItems(names)
        self.profile_combo.setCurrentText(name)
        self.profile_combo.blockSignals(False)
        self._refresh_epp_ui(active)
        self._refresh_lighting_ui(active)
        if self._tray is not None:
            if set(self._tray_profile_actions) != set(names):
                self._rebuild_tray_menu()
            for n, a in self._tray_profile_actions.items():
                a.setChecked(n == name)
        self.maxfans_pill.setChecked(self.control.shown_max_fans())
        if not self.control.pending_name:
            self.config.set("profile", active.get("base", "balanced"))

    def _tile_clicked(self, name):
        self._refresh_profile_ui()      # undo the click's own toggle until the apply lands
        self.control.switch(name)

    def _combo_changed(self, name):
        if name:
            self.control.switch(name)

    def _fans_tile_clicked(self):
        self._refresh_profile_ui()
        self._toggle_fans_window()

    def _toggle_fans_window(self):
        if self._fans_window is None:
            self._fans_window = FansWindow(self.control, self.controller, self.sensors, self, history=self.history)
            if self._support is not None:
                self._fans_window.apply_capabilities(self._support)
        w = self._fans_window
        if w.isVisible():
            w.hide()
            return
        w.select(self.control.active_name())
        w.resize(SIZE["fans_window_w"], max(self.height(), SIZE["fans_window_h"]))
        w.move(max(0, self.x() - w.width() - 5), self.y())
        w.show()
        w.raise_()

    # ------------------------------------------------------------------
    # Max Fans
    # ------------------------------------------------------------------

    def _toggle_max_fans(self, checked):
        def go():
            try:
                active_name = self.control.active_name()
            except Exception:
                active_name = None

            # Timeline recording is best-effort and never blocks or reorders the write.
            try:
                before_mf = max_fans_state.load()
            except Exception:
                before_mf = None

            def record(ok):
                try:
                    after_mf = max_fans_state.load()
                    before, after = timeline.max_fans_goal_states(before_mf or {}, after_mf, checked, ok=ok)
                    timeline.record_goal_change(
                        goal=after["goal"], previous_goal=before["goal"],
                        before=before, after=after, profile=active_name, ok=ok,
                        defer=True,
                    )
                except Exception as exc:  # best-effort: the hardware result stands
                    logging.getLogger(__name__).warning(
                        "timeline recording failed for Max Fans: %s: %s", type(exc).__name__, str(exc)[:200])

            try:
                message = authority.set_max_fans(checked)
            except Exception:
                record(False)
                raise
            record(True)
            return message

        self.control._submit("Max Fans", go)

    def read_timeline(self, limit=50):
        return timeline.read_entries(limit=limit, newest_first=True)

    # ------------------------------------------------------------------
    # Lighting
    # ------------------------------------------------------------------

    def _change_brightness(self, level, label):
        devices = _LIGHT_TARGETS[self.light_target.currentIndex()][1]
        self._highlight_brightness(level)

        target = self.control.active_name()
        def go():
            failed = authority.set_field("brightness", level, target, devices=devices)
            self.config.set("brightness", level)
            return f"Brightness {label}" + (f" ({', '.join(failed)} not responding)" if failed else "")
        self.control._submit("Brightness", go)

    def _highlight_brightness(self, level):
        for lv, t in self._bright_tiles.items():
            t.setChecked(lv == level)

    def _refresh_lighting_ui(self, profile):
        self._lighting_syncing = True
        lighting = profile.get("lighting") or {}
        for device, (mode_combo, color_combo) in self._lighting_combos.items():
            setting = lighting.get(device) or {}
            mode = setting.get("mode")
            color = setting.get("color", "red")
            mode_combo.blockSignals(True)
            color_combo.blockSignals(True)
            mode_combo.setCurrentIndex(max(0, mode_combo.findData(mode)))
            color_combo.setCurrentIndex(max(0, color_combo.findData(color)))
            kb = bool(self._support and self._support["supported"]
                      and self._support["capabilities"]["keyboard_backlight"]["available"])
            mode_combo.setEnabled(kb)
            color_combo.setEnabled(mode is not None and kb)
            mode_combo.blockSignals(False)
            color_combo.blockSignals(False)
        self._lighting_syncing = False

    def _lighting_changed(self, device):
        if self._lighting_syncing:
            return
        name = self.control.shown()["name"]
        mode_combo, color_combo = self._lighting_combos[device]
        mode = mode_combo.currentData()
        setting = None if mode is None else {"mode": mode, "color": color_combo.currentData()}
        brightness = self.config.get("brightness", "medium")
        self.control._submit(f"Lighting → {device}",
                             lambda: authority.set_lighting(name, device, setting, brightness))

    # ------------------------------------------------------------------
    # Screen brightness
    # ------------------------------------------------------------------

    def _screen_slider_moved(self, value):
        self.screen_panel.value.setText(f"{value}%")
        if not self._screen_write_timer.isActive():
            self._screen_write_timer.start()

    def _apply_screen_brightness(self):
        value = self.screen_slider.value()
        self._screen_last_write = time.monotonic()
        try:
            self.screen.set(value)
        except Exception as e:
            logging.getLogger("z13.screen").error("Screen brightness %d%% failed: %s", value, e)
            self.status_bar.showMessage(f"Screen brightness failed: {e}", 8000)

    def _sync_screen_brightness(self, force=False):
        """Follow brightness changed elsewhere (Fn keys, Plasma's slider, dim-on-idle)."""
        if not self.screen.available() or self.screen_slider.isSliderDown():
            return
        if not force and (self._screen_write_timer.isActive()
                          or time.monotonic() - self._screen_last_write < SCREEN_FOLLOW_GRACE_S):
            return
        value = self.screen.get()
        if value is None:
            return
        value = max(MIN_PERCENT, value)
        self.screen_slider.blockSignals(True)
        self.screen_slider.setValue(value)
        self.screen_slider.blockSignals(False)
        self.screen_panel.value.setText(f"{value}%")

    # ------------------------------------------------------------------
    # Battery
    # ------------------------------------------------------------------

    def _apply_battery_limit(self):
        value = self.battery_slider.value()
        self.batt_100.setChecked(value == 100)
        profile = self.control.active()
        self.control.save(dict(profile, battery_limit=value), "battery_limit")

    def _battery_100(self):
        self.battery_slider.setValue(100)
        self._apply_battery_limit()

    # ------------------------------------------------------------------
    # Startup service
    # ------------------------------------------------------------------

    def _toggle_startup(self, on):
        verb = "enable" if on else "disable"
        self.control._submit(f"Run on Startup {'on' if on else 'off'}",
                             lambda: host.run(["systemctl", "--user", verb, _SERVICE], timeout=15))

    # ------------------------------------------------------------------
    # Updates
    # ------------------------------------------------------------------

    def _check_updates(self, force=False):
        if self._update_thread and self._update_thread.isRunning():
            return
        self._update_thread = UpdateCheckThread(force, self)
        self._update_thread.finished_rows.connect(self._updates_done)
        self._update_thread.start()

    def _updates_done(self, rows):
        # Only installable rows count as "updates"; tracking-only rows (kernel,
        # asusctl, community repos) are roadmap input and live in the dialog.
        new = [r for r in rows if r["new"] and r.get("installer")]
        self._new_updates = new
        n = len(new)
        if n:
            self.version_label.setText(f"Version: {APP_VERSION} — {n} upstream update{'s' if n > 1 else ''}")
            self.version_label.setProperty("link", True)
            set_tone(self.version_label, "accent")
            self.btn_updates.setText(f"Updates ({n})")
        else:
            self.version_label.setText(f"Version: {APP_VERSION}")
            self.version_label.setProperty("link", False)
            set_tone(self.version_label, "")
            self.btn_updates.setText("Updates")
        keys = sorted(f"{r['id']}:{r['latest']}" for r in new)
        if keys and keys != self.config.get("updates_notified", []) and self._tray is not None:
            names = ", ".join(f"{r['label'].split(' (')[0]} {r['latest']}" for r in new[:4])
            self._tray.showMessage("Z13-Helper — upstream updates", names,
                                   QSystemTrayIcon.MessageIcon.Information, 6000)
            self.config.set("updates_notified", keys)

    # ------------------------------------------------------------------
    # Error log
    # ------------------------------------------------------------------

    def _open_error_log(self, show_crashes=False):
        from log_dialog import LogDialog
        if self._log_dialog is None:
            self._log_dialog = LogDialog(self, on_logging=self.set_logging)
        self._log_dialog.refresh(show_crashes=show_crashes)
        self._log_dialog.show()
        self._log_dialog.raise_()
        self._log_dialog.activateWindow()
        self._errors_unseen = 0
        self.error_badge.hide()

    def _make_fan_trace(self):
        """The desktop watchdog's trace file, or None when logging is off."""
        if not app_log.to_disk():
            return None
        try:
            return FanTrace.to_file(app_log.fan_trace_path("desktop"), self._sensors, "desktop")
        except OSError as e:
            logging.getLogger("z13.fans").warning("No fan trace: %s", e)
            return None

    def set_logging(self, enabled):
        """The Error log's checkbox: record the choice in install.json (the Decky
        plugin reads it on its next start) and apply it to this run. Returns an
        error message, or None."""
        try:
            install_record.set_logging(enabled)
        except OSError as e:
            logging.getLogger("z13").warning("Could not save the logging choice: %s", e)
            return f"Could not save the choice: {e}"
        app_log.set_to_disk(enabled)
        old, self._fan_watchdog.trace = self._fan_watchdog.trace, None
        if old is not None:     # close it first: a new trace reuses the same logger
            for h in list(old.log.handlers):
                old.log.removeHandler(h)
                h.close()
        self._fan_watchdog.trace = self._make_fan_trace()
        return None

    def _bump_error_badge(self, n=1):
        if self._log_dialog is not None and self._log_dialog.isVisible():
            return
        self._errors_unseen += n
        self.error_badge.setText(f"⚠ {self._errors_unseen} error{'s' if self._errors_unseen != 1 else ''}")
        self.error_badge.show()

    def _on_error_logged(self):
        self._bump_error_badge()

    def _on_crash_reported(self, path, summary):
        self.status_bar.showMessage(f"Error caught and saved: {summary[:90]}", 15000)
        self._notify_crash(f"An error was caught and saved ({summary[:80]}). See Help → Error log.")

    def _notify_crash(self, text):
        # One tray notice a minute at most: a failing timer slot would otherwise
        # notify every tick.
        if self._tray is None or time.monotonic() - self._last_crash_notice < 60:
            return
        self._last_crash_notice = time.monotonic()
        self._tray.showMessage("Z13-Helper", text, QSystemTrayIcon.MessageIcon.Warning, 6000)

    def _open_compute(self):
        if getattr(self, "_compute_dialog", None) is None:
            self._compute_dialog = ComputeDialog(self)
        self._compute_dialog.show()
        self._compute_dialog.raise_()

    def _check_post_update(self):
        """Read-only status of the After SteamOS update checks; says "SteamOS updated: N tasks"."""
        repo = install_record.repo_path(install_record.load())
        if not repo:
            return
        self._pu_thread = PostUpdateThread(repo, False, self)
        self._pu_thread.done.connect(self._post_update_banner)
        self._pu_thread.start()

    def _post_update_banner(self, status):
        text = post_update_view.tray_text(status)
        self._post_update_text = text
        event = hw_signals.UPDATE_ATTENTION
        if text:
            self._signals_active[event] = time.monotonic()
        else:
            self._signals_active.pop(event, None)
            self._signals_shown_at.pop(event, None)
        self._tick_hardware_signals()
        if self._tray is not None:
            self._tray.setToolTip("Z13-Helper" + (f"\n{text}" if text else ""))
            self._rebuild_tray_menu()
            if text and text != self.config.get("post_update_notified", ""):
                self._tray.showMessage("Z13-Helper", text, QSystemTrayIcon.MessageIcon.Warning, 8000)
                self.config.set("post_update_notified", text)

    # Screen refresh (Desktop Mode, kscreen-doctor; slow calls run off the GUI thread)
    def _load_refresh_choices(self):
        threading.Thread(target=lambda: self._refreshChoices.emit(self._refresh_ctl.choices()),
                         daemon=True).start()

    def _fill_refresh_choices(self, choices):
        self.refresh_combo.clear()
        for hz, mode in choices:
            self.refresh_combo.addItem(f"{hz} Hz", hz)
            if mode.current:
                self.refresh_combo.setCurrentIndex(self.refresh_combo.count() - 1)
        self.refresh_combo.setEnabled(bool(choices))
        self.refresh_back.setEnabled(self._refresh_ctl.previous is not None)
        note = getattr(self, "_refresh_note", "")
        self.refresh_panel.right.setText(note or ("" if choices else "no modes reported"))

    def _run_refresh(self, fn):
        self._refresh_note = ""
        self.refresh_combo.setEnabled(False)
        self.refresh_back.setEnabled(False)

        def go():
            ok, msg = fn()
            self._refreshDone.emit(ok, msg)
        threading.Thread(target=go, daemon=True).start()

    def _refresh_picked(self, _index):
        hz = self.refresh_combo.currentData()
        if hz is not None:
            self._run_refresh(lambda: self._refresh_ctl.set_refresh(hz))

    def _refresh_back(self):
        self._run_refresh(self._refresh_ctl.back)

    def _refresh_finished(self, ok, msg):
        # Kept in a note so the reload below does not clear it; a failure or
        # rollback is marked, a success shows the message as is.
        self._refresh_note = msg if ok else f"⚠ {msg}"
        self.refresh_panel.right.setText(self._refresh_note)
        self._load_refresh_choices()

    def _open_updates(self):
        if self._updates_dialog is None:
            self._updates_dialog = UpdatesDialog(self)
            self._updates_dialog.finished.connect(lambda _r: self._updates_done(update_watch.summary()))
        self._updates_dialog.populate(update_watch.summary())
        self._updates_dialog.show()
        self._updates_dialog.raise_()

    def _open_timeline(self):
        dialog = TimelineDialog(self, rollback=self._rollback_timeline_entry)
        dialog.exec()

    def _rollback_timeline_entry(self, entry):
        """Validate a rollback record, then run it on the hardware worker.

        The apply can take seconds (a profile restore has a long budget), so it
        never runs on the Qt thread inside the modal dialog; it queues behind
        any other hardware write like every other control. The dialog gets an
        immediate (ok, message); the outcome shows in the status bar and the
        rollback's own entry appears in the timeline.
        """
        spec = timeline.rollback_spec(entry)
        if spec is None:
            return False, "This rollback record format is not supported."
        if not self.control.writes_allowed():
            return False, "Unsupported machine: hardware controls are disabled."
        if spec["kind"] in timeline.SETTING_KINDS and not spec.get("profile"):
            return False, timeline.SETTING_NO_PROFILE_REASON

        def go():
            kind = spec["kind"]
            if kind == "profile":
                if profiles.get_profile(spec["profile"]) is None:
                    raise RuntimeError("The saved profile no longer exists.")
                return authority.apply_profile(spec["profile"], skip_hooks=True)
            if kind == "goal":
                target = spec["goal"] == "max"
                before_mf = max_fans_state.load() or {}
                active_name = profiles.active_name()
                message = authority.set_max_fans(target)
                after_mf = max_fans_state.load() or {}
                before, after = timeline.max_fans_goal_states(before_mf, after_mf, target)
                timeline.record_goal_change(goal=after["goal"], previous_goal=before["goal"],
                                            before=before, after=after, profile=active_name, defer=True)
                return message
            # Write into the profile the entry came from, never whichever is active now.
            target = profiles.get_profile(spec["profile"])
            if target is None:
                raise RuntimeError(f"Profile {spec['profile']!r} no longer exists.")
            target[kind] = spec["value"]
            return authority.edit(target, kind)

        self.control._submit("Timeline rollback", go)
        return True, "Rollback queued. The result shows in the status bar and adds a new timeline entry."

    # ------------------------------------------------------------------
    # Telemetry tick
    # ------------------------------------------------------------------

    def _tick(self):
        if time.monotonic() - self._support_probed >= CAPABILITY_REPROBE_S:
            try:
                self.reprobe_capabilities()
            except Exception:
                logging.getLogger("z13.platform").exception("capability reprobe failed")
        try:
            cpu = self.sensors.get_cpu_temp()
            gpu = self.sensors.get_gpu_temp_labeled()
            fan1, fan2 = self.sensors.get_fan_speeds()
            self.history.add(time.monotonic(), cpu[0] if cpu else None,
                             gpu[0] if gpu else None, fan1, fan2)
            fw = self._fans_window
            if fw is not None and fw.isVisible() and hasattr(fw, "history_chart"):
                fw.history_chart.update()
            parts = []
            for name, got in (("CPU", cpu), ("GPU", gpu)):
                if got is None:
                    parts.append(f"{name} unavailable")
                else:
                    parts.append(f"{name} {got[0]:.0f}°C ({got[1]})")
            if fan1 is not None and fan2 is not None:
                parts.append(f"Fans {fan1}/{fan2}RPM")   # fan1 = CPU side, fan2 = GPU side
            elif fan1 is not None:
                parts.append(f"Fan {fan1}RPM")
            elif fan2 is not None:
                parts.append(f"Fan {fan2}RPM")
            else:
                parts.append("Fans unavailable")
            text = "  ".join(parts)
            self._show_readings(cpu, gpu, fan1, fan2)
            if self._tray is not None:
                self._tray.setToolTip("Z13-Helper\n" + text.replace("  ", "\n"))
        except Exception:
            pass
        try:
            b = self.sensors.get_battery()
            cap, st, pw = b.get("capacity"), b.get("status") or "", b.get("power_w")
            self.stat_batt.value.setText(f"{cap}%" if cap is not None else "--")
            if st == "Discharging":
                self.power_label.setText(f"On battery · {pw:.1f} W" if pw else "On battery")
            elif st:
                self.power_label.setText("On AC" + (f" · {st.lower()}" if st not in ("Charging",) else " · charging"))
        except Exception:
            pass
        try:
            r = battery_readout.current(battery_readout.BAT_ROOT, self.battery_slider.value(),
                                        smoother=self._batt_smoother)
            self.batt_readout.setText("" if r["state"] == "Unavailable" else r["text"])
        except Exception:
            pass
        # Decides and enqueues only; the recovery runs on the worker.
        self._show_fan_message(self._fan_runner.tick())
        live_base = profiles.normalize_platform_profile(self.sensors.get_platform_profile())
        if live_base != getattr(self, "_live_base", None):
            self._refresh_profile_ui()
        if self.isVisible():
            self._sync_screen_brightness()

    def _show_readings(self, cpu, gpu, fan1, fan2):
        """The status strip: temperatures with the sensor they come from, both fan speeds."""
        for tile, got in ((self.stat_cpu, cpu), (self.stat_gpu, gpu)):
            if got is None:
                tile.set("--", "unavailable")
            else:
                tile.set(f"{got[0]:.0f}°C", str(got[1]))
        if fan1 is not None and fan2 is not None:
            self.stat_fans.set(f"{fan1} · {fan2}", "CPU side · GPU side")
        elif fan1 is not None or fan2 is not None:
            self.stat_fans.set(str(fan1 if fan1 is not None else fan2), "one fan reporting")
        else:
            self.stat_fans.set("--", "unavailable")

    def _show_fan_message(self, msg):
        if msg:
            logging.getLogger("z13.fans").warning("Fan watchdog: %s", msg)
            self.status_bar.showMessage(msg, 8000)

    @pyqtSlot(str, object)
    def _on_fan_recovery_done(self, label, result):
        self._show_fan_message(self._fan_runner.on_done(label, result))

    # ------------------------------------------------------------------
    # Side button listener
    # ------------------------------------------------------------------

    def _start_side_button_listener(self):
        """Bind the Armoury Crate side button to show/hide.

        Preferred path: read the 'Asus WMI hotkeys' evdev device (KEY_PROG3 =
        202). Inside the Flatpak the sandbox drops the 'users'/'input' groups,
        so the reader runs on the host via `flatpak-spawn --host` and streams
        PRESS lines back. Legacy InputPlumber D-Bus fallback kept for machines
        where InputPlumber still owns the button.
        """
        if host.in_flatpak():
            if self._start_host_side_button_reader():
                return
        else:
            device, code = find_side_button_device()
            if device:
                gestures = GestureDetector()

                def on_key(ev):
                    if ev != code:
                        return
                    if gesture_for_app(gestures, time.monotonic()) == "cycle":
                        self.sideButtonCycle.emit()
                    else:
                        self.sideButtonPressed.emit()
                self._evdev_listener = EvdevListener(device, on_key)
                self._evdev_listener.start()
                self.button_label.setText(f"Side button: evdev {os.path.basename(device)}")
                return
        self._start_inputplumber_dbus_listener()

    def _start_host_side_button_reader(self) -> bool:
        reader_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "evdev_listener.py")
        try:
            with open(reader_src) as f:
                source = f.read()
        except OSError as exc:
            self.button_label.setText(f"Side button: cannot read reader: {exc}")
            return False
        try:
            subprocess.run(["flatpak-spawn", "--host", "pkill", "-f", _SIDE_BUTTON_READER_MATCH],
                           capture_output=True, timeout=5)
        except Exception:
            pass
        try:
            proc = subprocess.Popen(
                ["flatpak-spawn", "--host", "--watch-bus", "python3", "-u", "-", "--emit", _SIDE_BUTTON_READER_TAG],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        except Exception as exc:
            self.button_label.setText(f"Side button: reader failed: {exc}")
            return False
        try:
            proc.stdin.write(source)
            proc.stdin.close()
        except Exception as exc:
            self.button_label.setText(f"Side button: stdin error: {exc}")
            proc.terminate()
            return False
        self._host_reader_proc = proc

        def pump():
            try:
                for line in proc.stdout:
                    if line.strip() == "PRESS":
                        self.sideButtonPressed.emit()
                    elif line.strip() == "CYCLE":
                        self.sideButtonCycle.emit()
            except Exception:
                logging.getLogger("z13.button").exception("Side-button reader pipe failed")
            rc = proc.poll()
            if not getattr(self, "_quitting", False):
                # The button is dead until the app restarts (ROADMAP: self-heal is open).
                logging.getLogger("z13.button").error(
                    "Side-button host reader exited (rc %s); the button won't open the window "
                    "until the app restarts", rc)
        threading.Thread(target=pump, daemon=True).start()
        self.button_label.setText("Side button: active")
        return True

    def _stop_side_button_listener(self):
        self._quitting = True    # the reader's exit from here on is expected, not an error
        if self._host_reader_proc is not None:
            try:
                self._host_reader_proc.terminate()
            except Exception:
                pass
            try:
                subprocess.run(["flatpak-spawn", "--host", "pkill", "-f", _SIDE_BUTTON_READER_MATCH],
                               capture_output=True, timeout=5)
            except Exception:
                pass
            self._host_reader_proc = None
        if self._evdev_listener is not None:
            try:
                self._evdev_listener.stop()
            except Exception:
                pass
            self._evdev_listener = None

    def _start_inputplumber_dbus_listener(self):
        bus = QDBusConnection.systemBus()
        if not bus.isConnected():
            self.button_label.setText("Side button: unavailable")
            return
        try:
            r = subprocess.run(["dbus-send", "--system", "--print-reply", f"--dest={_INPUTPLUMBER_SERVICE}",
                                _COMPOSITE_DEV_PATH, f"{_COMPOSITE_DEV_IFACE}.SetTargetDevices",
                                "array:string:" + ",".join(_TARGET_DEVICES_WITH_DBUS)],
                               capture_output=True, text=True, timeout=3)
            if r.returncode != 0:
                self.button_label.setText("Side button: unavailable (InputPlumber)")
                return
            self._target_devices_set = True
        except Exception:
            self.button_label.setText("Side button: unavailable")
            return
        try:
            r = subprocess.run(["dbus-send", "--system", "--print-reply", f"--dest={_INPUTPLUMBER_SERVICE}",
                                _COMPOSITE_DEV_PATH, "org.freedesktop.DBus.Properties.Set",
                                f"string:{_COMPOSITE_DEV_IFACE}", "string:InterceptMode",
                                f"variant:uint32:{_INTERCEPT_MODE_ALL}"],
                               capture_output=True, text=True, timeout=3)
            self._intercept_mode_set = r.returncode == 0
        except Exception:
            pass
        connected = []
        for n in range(4):
            path = f"/org/shadowblip/InputPlumber/devices/target/dbus{n}"
            if bus.connect(_INPUTPLUMBER_SERVICE, path, _INPUTPLUMBER_IFACE, "InputEvent", "sd",
                           self._on_inputplumber_dbus):
                connected.append(f"dbus{n}")
        self.button_label.setText("Side button: InputPlumber" if connected else "Side button: unavailable")

    @pyqtSlot("QString", "double")
    def _on_inputplumber_dbus(self, event: str, value: float):
        if event == _QUICK_ACCESS_EVENT and value > 0.5:
            self._toggle_window()

    def _reset_intercept_mode(self):
        if not self._intercept_mode_set:
            return
        try:
            subprocess.run(["dbus-send", "--system", f"--dest={_INPUTPLUMBER_SERVICE}", _COMPOSITE_DEV_PATH,
                            "org.freedesktop.DBus.Properties.Set", f"string:{_COMPOSITE_DEV_IFACE}",
                            "string:InterceptMode", f"variant:uint32:{_INTERCEPT_MODE_NONE}"],
                           capture_output=True, timeout=3)
        except Exception:
            pass


if __name__ == "__main__":
    controller = HardwareController()
    sensors = SensorReader()
    config = ConfigManager(_CONFIG_PATH)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    window = DashboardUI(controller, sensors, config)
    window.show()
    sys.exit(app.exec())
