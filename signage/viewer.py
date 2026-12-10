"""Fullscreen local images; repaint only after a new image has decoded."""
import argparse
import logging
import signal
import subprocess
import sys
import time

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QColor, QPainter, QPixmap
from PyQt5.QtWidgets import QApplication, QWidget

from signage.common import CANVAS_BACKGROUND, SnapshotStore, load_config
from signage.display import apply_display_power
from signage.schedule import displays_on, pacific_now

LOG = logging.getLogger("signage.viewer")
SCREEN_SETTLE_SECONDS = 4


class MenuWindow(QWidget):
    def __init__(self, screen, store, title):
        super().__init__()
        self.store = store
        self.title = title
        self.image = QPixmap()
        self.version = None
        self.setWindowFlags(Qt.FramelessWindowHint)
        self.setCursor(Qt.BlankCursor)
        self.setStyleSheet(f"background-color:{CANVAS_BACKGROUND}")
        # Allocate without mapping on the default monitor. QtWayland uses this
        # QScreen's wl_output in its xdg_toplevel.set_fullscreen request.
        self.winId()
        self.windowHandle().setScreen(screen)
        self.showFullScreen()
        self.refresh()

    def refresh(self):
        try:
            stat = self.store.manifest.stat()
            version = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return
        if version == self.version:
            return
        current = self.store.current()
        if current:
            image = QPixmap()
            if image.loadFromData(current[1], "PNG") and not image.isNull():
                self.image = image  # Decoded before replacing the image being painted.
                self.version = version
                self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(CANVAS_BACKGROUND))
        if not self.image.isNull():
            size = self.image.size().scaled(self.size(), Qt.KeepAspectRatio)
            x = (self.width() - size.width()) // 2
            y = (self.height() - size.height()) // 2
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.drawPixmap(x, y, size.width(), size.height(), self.image)
        else:
            painter.setPen(Qt.white)
            painter.drawText(self.rect(), Qt.AlignCenter, f"Common Block\n{self.title}\nWaiting for first menu")


def matching_screens(config, screens):
    """An absent connector must never fall back to another screen."""
    by_name = {screen.name(): screen for screen in screens}
    return {name: by_name.get(channel["output"]) for name, channel in config["channels"].items()}


def reconcile_windows(config, app, windows, *, ready_outputs=None):
    sizes = {}
    for name, screen in matching_screens(config, app.screens()).items():
        window = windows.get(name)
        if window is not None and (screen is None or window.windowHandle().screen() != screen):
            # A disconnect can move the old fullscreen surface to another output.
            window.close()
            del windows[name]
            window = None
        if screen is None:
            continue
        geometry = screen.geometry()
        if window is None:
            if ready_outputs is not None and screen.name() not in ready_outputs:
                continue
            LOG.info("%s on %s (%dx%d)", name, screen.name(), geometry.width(), geometry.height())
            window = windows[name] = MenuWindow(
                screen, SnapshotStore(config["cache_dir"], config["location"], name), name.title())
        window.refresh()
        sizes[name] = [round(geometry.width() * screen.devicePixelRatio()),
                       round(geometry.height() * screen.devicePixelRatio())]
    return sizes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/etc/cbbc-signage/config.json")
    parser.add_argument("--list-outputs", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    app = QApplication(sys.argv[:1])
    if args.list_outputs:
        print("\n".join(screen.name() for screen in app.screens()))
        return
    config = load_config(args.config)
    if app.platformName() != "wayland":
        raise SystemExit("Start the viewer inside the labwc session with QT_QPA_PLATFORM=wayland")
    app.setQuitOnLastWindowClosed(False)
    app.setOverrideCursor(Qt.BlankCursor)
    windows = {}
    last_power = None
    last_error = None
    restored_outputs = None
    screen_ready_at = {}

    def defer_mapping(output):
        screen_ready_at[output] = time.monotonic() + SCREEN_SETTLE_SECONDS

    def reconcile():
        ready = ()
        if last_power:
            now = time.monotonic()
            ready = tuple(name for name in restored_outputs or () if now >= screen_ready_at.get(name, 0))
        reconcile_windows(config, app, windows, ready_outputs=ready)

    def watch_screen(screen):
        output = screen.name()
        screen.geometryChanged.connect(lambda *_: defer_mapping(output))
        defer_mapping(output)

    def screen_removed(screen):
        defer_mapping(screen.name())
        reconcile()

    def check_topology():
        nonlocal last_power, last_error, restored_outputs
        try:
            latest = load_config(args.config)
        except (OSError, ValueError, KeyError, TypeError) as error:
            config_error = f"Keeping previous display settings: {error}"
        else:
            config_error = None
            config["display_schedule"] = latest["display_schedule"]
            for name, channel in config["channels"].items():
                channel["rotation"] = latest["channels"][name].get("rotation", "normal")
        try:
            powered = displays_on(config["display_schedule"], pacific_now())
            if powered != last_power:
                LOG.info("Scheduled HDMI power: %s", "on" if powered else "off")
                last_power = powered
                restored_outputs = None
                if powered:
                    for window in windows.values():
                        window.close()
                    windows.clear()
            outputs = apply_display_power(config, powered, restored_outputs=restored_outputs)
            if powered:
                # Qt may still advertise the old outputs while the TVs renegotiate HDMI.
                for output in set(outputs).difference(restored_outputs or ()):
                    defer_mapping(output)
            restored_outputs = outputs
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            output_error = f"Could not configure displays; retrying: {error}"
        else:
            output_error = None
            if powered:
                expected = {channel["output"] for channel in config["channels"].values()}
                missing = expected.difference(restored_outputs)
                if missing:
                    output_error = f"Waiting for a usable HDMI mode on {', '.join(sorted(missing))}"
        errors = (config_error, output_error)
        if errors != last_error:
            for message in errors:
                if message:
                    LOG.warning("%s", message)
            last_error = errors

    # Keep the GUI event loop responsive to signals and display hotplug events.
    timer = QTimer()
    timer.timeout.connect(reconcile)
    timer.start(1000)
    outputs_timer = QTimer()
    outputs_timer.timeout.connect(check_topology)
    outputs_timer.start(10000)
    app.screenRemoved.connect(screen_removed)
    app.screenAdded.connect(watch_screen)
    for screen in app.screens():
        watch_screen(screen)
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    check_topology()
    reconcile()
    raise SystemExit(app.exec_())


if __name__ == "__main__":
    main()
