"""Qt offscreen checks: no physical display or X server is needed."""
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PyQt5.QtWidgets import QApplication
from PIL import Image

from signage.common import SnapshotStore
from signage.viewer import MenuWindow, main, matching_screens, reconcile_windows

ROOT = Path(__file__).resolve().parents[1]


def png(color):
    stream = io.BytesIO()
    Image.new("RGB", (100, 100), color).save(stream, "PNG")
    return stream.getvalue()


class ViewerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        (ROOT / "output" / "tmp").mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=ROOT / "output" / "tmp")
        self.addCleanup(temporary.cleanup)
        self.store = SnapshotStore(temporary.name, "lmt", "food")
        self.store.publish(png("red"), {})
        self.window = MenuWindow(self.app.primaryScreen(), self.store, "Food")
        self.addCleanup(self.window.close)

    def test_unchanged_snapshot_does_not_request_repaint(self):
        with patch.object(self.window, "update") as update:
            self.window.refresh()
            update.assert_not_called()

    def test_corrupt_replacement_preserves_displayed_pixels(self):
        before = self.window.image.toImage()
        self.store.manifest.write_text("invalid manifest")
        self.window.refresh()
        self.assertEqual(self.window.image.toImage(), before)

    def test_new_snapshot_replaces_only_after_loading(self):
        before = self.window.image.toImage()
        self.store.publish(png("blue"), {})
        self.window.refresh()
        self.assertNotEqual(self.window.image.toImage(), before)
        restarted = MenuWindow(self.app.primaryScreen(), self.store, "Food")
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.image.toImage(), self.window.image.toImage())

    def test_screen_selection_uses_connector_names_not_enumeration_order(self):
        food, drinks = Mock(), Mock()
        food.name.return_value = "HDMI-A-1"
        drinks.name.return_value = "HDMI-A-2"
        config = {"channels": {"food": {"output": "HDMI-A-1"}, "drinks": {"output": "HDMI-A-2"}}}
        self.assertEqual(matching_screens(config, [drinks, food]), {"food": food, "drinks": drinks})

    def test_unplugged_food_window_is_closed_instead_of_appearing_on_drinks(self):
        screen = Mock()
        screen.name.return_value = "HDMI-A-2"
        screen.geometry().width.return_value = 1920
        screen.geometry().height.return_value = 1080
        screen.devicePixelRatio.return_value = 1
        app = Mock()
        app.screens.return_value = [screen]
        food_window, drinks_window = Mock(), Mock()
        drinks_window.windowHandle().screen.return_value = screen
        windows = {"food": food_window, "drinks": drinks_window}
        config = {"channels": {"food": {"output": "HDMI-A-1"}, "drinks": {"output": "HDMI-A-2"}}}
        with patch("signage.viewer.MenuWindow") as create:
            sizes = reconcile_windows(config, app, windows)
            create.assert_not_called()
        food_window.close.assert_called_once()
        self.assertNotIn("food", windows)
        drinks_window.windowHandle().setScreen.assert_not_called()
        self.assertEqual(sizes, {"drinks": [1920, 1080]})

    def test_wake_waits_for_each_real_screen_to_settle_before_fullscreen(self):
        def screen(output):
            result = Mock()
            result.name.return_value = output
            result.geometry().width.return_value = 1080
            result.geometry().height.return_value = 1920
            result.devicePixelRatio.return_value = 1
            return result

        def create_window(output, *_):
            result = Mock()
            result.windowHandle().screen.return_value = output
            return result

        outputs = ("HDMI-A-1", "HDMI-A-2")
        original_screens = [screen(output) for output in outputs]
        food, drinks = [screen(output) for output in outputs]
        app = Mock()
        app.platformName.return_value = "wayland"
        app.screens.return_value = original_screens
        repaint, topology = Mock(), Mock()
        config = {"cache_dir": self.store.directory.parent.parent, "location": "lmt", "display_schedule": {},
                  "channels": {"food": {"output": outputs[0]}, "drinks": {"output": outputs[1]}}}

        with patch.multiple("signage.viewer", QApplication=Mock(return_value=app),
                            QTimer=Mock(side_effect=[repaint, topology]),
                            load_config=Mock(return_value=config)), \
                patch("signage.viewer.sys.argv", ["viewer"]), patch("signage.viewer.signal.signal"), \
                patch("signage.viewer.time.monotonic", return_value=0) as clock, \
                patch("signage.viewer.displays_on", return_value=False) as power, \
                patch("signage.viewer.apply_display_power", side_effect=lambda _, on, **__: outputs if on else None), \
                patch("signage.viewer.MenuWindow", side_effect=create_window) as create:
            def event_loop():
                refresh = repaint.timeout.connect.call_args.args[0]
                check_power = topology.timeout.connect.call_args.args[0]
                removed = app.screenRemoved.connect.call_args.args[0]
                added = app.screenAdded.connect.call_args.args[0]

                clock.return_value = 10
                power.return_value = True
                check_power()
                refresh()
                create.assert_not_called()

                clock.return_value = 11
                app.screens.return_value = [screen("")]
                for output in original_screens:
                    removed(output)
                clock.return_value = 13
                app.screens.return_value = [food, drinks]
                added(food)
                added(drinks)
                clock.return_value = 15
                food.geometryChanged.connect.call_args.args[0]()
                refresh()
                create.assert_not_called()

                clock.return_value = 17
                refresh()
                self.assertEqual([call.args[0] for call in create.call_args_list], [drinks])
                clock.return_value = 19
                refresh()
                self.assertEqual([call.args[0] for call in create.call_args_list], [drinks, food])
                return 0

            app.exec_.side_effect = event_loop
            with self.assertRaises(SystemExit) as exited:
                main()
            self.assertEqual(exited.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
