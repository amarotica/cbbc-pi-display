from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from signage.control import main as signagectl
from signage.desktop_setup import BEGIN, find_session, install_autostart, migrate_config
from signage.display import apply_display_power, configure_outputs, parse_outputs, set_output_power
from signage.schedule import DEFAULT_SCHEDULE, displays_on

ROOT = Path(__file__).resolve().parents[1]
OUTPUTS = '''HDMI-A-1 "First TV (HDMI-A-1)"
  Enabled: yes
  Modes:
    1920x1080 px, 60.000000 Hz (preferred, current)
    1280x720 px, 60.000000 Hz
  Position: 0,0
  Transform: normal
  Scale: 1.000000
HDMI-A-2 "Second TV (HDMI-A-2)"
  Enabled: yes
  Modes:
    1920x1080 px, 60.000000 Hz (preferred, current)
  Position: 1920,0
  Transform: normal
  Scale: 1.000000
'''


class DisplayTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((ROOT / "config.example.json").read_text())
        # Tests below start from unrotated physical outputs unless stated otherwise.
        for channel in self.config["channels"].values():
            channel["rotation"] = "normal"
        self.outputs = parse_outputs(OUTPUTS)

    def test_correct_existing_layout_never_applies_a_display_change(self):
        with patch("signage.display.read_outputs", return_value=self.outputs), patch("signage.display.subprocess.run") as run:
            configure_outputs(self.config)
            run.assert_not_called()

    def test_mirrored_outputs_are_extended_in_one_transaction(self):
        self.outputs[1]["position"] = (0, 0)
        with patch("signage.display.read_outputs", return_value=self.outputs), patch("signage.display.subprocess.run") as run:
            configure_outputs(self.config)
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command.count("--output"), 2)
        self.assertIn("HDMI-A-1", command)
        self.assertIn("HDMI-A-2", command)
        self.assertIn("1920,0", command)

    def test_portrait_rotation_uses_transformed_width(self):
        self.config["channels"]["food"]["rotation"] = "left"
        with patch("signage.display.read_outputs", return_value=self.outputs), patch("signage.display.subprocess.run") as run:
            configure_outputs(self.config)
        command = run.call_args.args[0]
        self.assertIn("90", command)
        self.assertIn("1080,0", command)

    def test_portrait_defaults_rotate_both_outputs_counterclockwise(self):
        config = json.loads((ROOT / "config.example.json").read_text())
        with patch("signage.display.read_outputs", return_value=self.outputs), patch("signage.display.subprocess.run") as run:
            configure_outputs(config)
        command = run.call_args.args[0]
        self.assertEqual([command[i + 1] for i, arg in enumerate(command) if arg == "--transform"], ["90", "90"])
        self.assertEqual([command[i + 1] for i, arg in enumerate(command) if arg == "--pos"], ["0,0", "1080,0"])

    def test_already_rotated_portrait_outputs_are_not_reconfigured(self):
        config = json.loads((ROOT / "config.example.json").read_text())
        for output in self.outputs:
            output["transform"] = "90"
        self.outputs[1]["position"] = (1080, 0)
        with patch("signage.display.read_outputs", return_value=self.outputs), patch("signage.display.subprocess.run") as run:
            configure_outputs(config)
            run.assert_not_called()

    def test_missing_food_connector_never_changes_drinks_identity(self):
        with patch("signage.display.read_outputs", return_value=self.outputs[1:]), patch("signage.display.subprocess.run") as run:
            configure_outputs(self.config)
        command = run.call_args.args[0]
        self.assertIn("HDMI-A-2", command)
        self.assertNotIn("HDMI-A-1", command)
        self.assertEqual(command.count("--output"), 1)

    def test_disabled_connector_uses_preferred_mode(self):
        self.outputs[1].update(enabled=False, modes=[{"width": 1920, "height": 1080,
                                                     "refresh": "60.000000", "flags": "preferred"}])
        with patch("signage.display.read_outputs", return_value=self.outputs), patch("signage.display.subprocess.run") as run:
            configure_outputs(self.config)
        self.assertIn("1920x1080@60.000000Hz", run.call_args.args[0])

    def test_output_without_modes_does_not_block_other_output_rotation(self):
        self.config["channels"]["drinks"]["rotation"] = "right"
        self.outputs[0].update(enabled=False, modes=[])
        with patch("signage.display.read_outputs", return_value=self.outputs), patch("signage.display.subprocess.run") as run:
            restored = configure_outputs(self.config)
        self.assertEqual(restored, ("HDMI-A-2",))
        self.assertEqual(run.call_args.args[0], [
            "wlr-randr", "--output", "HDMI-A-2", "--on", "--mode", "1920x1080@60.000000Hz",
            "--transform", "270", "--scale", "1", "--pos", "0,0",
        ])

    def test_disabled_connector_without_preferred_flag_uses_advertised_mode(self):
        self.outputs[1].update(enabled=False, modes=[{"width": 1920, "height": 1080,
                                                     "refresh": "60.000000", "flags": ""}])
        with patch("signage.display.read_outputs", return_value=self.outputs), patch("signage.display.subprocess.run") as run:
            configure_outputs(self.config)
        run.assert_called_once()

    def test_output_mode_without_refresh_rate_is_supported(self):
        outputs = parse_outputs('HDMI-A-1 "TV"\n  Enabled: no\n  Modes:\n    1920x1080 px (preferred)\n')
        with patch("signage.display.read_outputs", return_value=outputs), patch("signage.display.subprocess.run") as run:
            configure_outputs(self.config)
        self.assertIn("1920x1080", run.call_args.args[0])

    def test_power_command_targets_only_configured_outputs_that_need_it(self):
        modes = [{"output": "HDMI-A-1", "power-mode": "off"},
                 {"output": "HDMI-A-2", "power-mode": "on"},
                 {"output": "DP-1", "power-mode": "on"}]
        with patch("signage.display.subprocess.run", side_effect=[
            Mock(stdout=json.dumps(modes)), Mock(stdout='{"errors":[]}'),
            Mock(stdout=json.dumps([modes[0], modes[2]])),
        ]) as run:
            set_output_power(self.config, False)
            set_output_power(self.config, False)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["wlopm", "--json"], ["wlopm", "--json", "--off", "HDMI-A-2"], ["wlopm", "--json"],
        ])

    def test_wake_reapplies_layout_once_even_if_compositor_reports_no_changes(self):
        with patch("signage.display.set_output_power") as power, \
                patch("signage.display.read_outputs", return_value=self.outputs) as read, \
                patch("signage.display.subprocess.run") as run:
            asleep = apply_display_power(self.config, False)
            self.assertIsNone(asleep)
            power.assert_called_once_with(self.config, False)
            read.assert_not_called()
            run.assert_not_called()

            restored = apply_display_power(self.config, True, restored_outputs=asleep)
            self.assertEqual(restored, ("HDMI-A-1", "HDMI-A-2"))
            power.assert_called_with(self.config, True)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0].count("--on"), 2)
            apply_display_power(self.config, True, restored_outputs=restored)
            run.assert_called_once()

    def test_wake_falls_back_to_layout_and_applies_it_again_when_second_head_returns(self):
        self.outputs[0]["position"] = (0, 0)
        with patch("signage.display.set_output_power", side_effect=ValueError("output missing")), \
                patch("signage.display.read_outputs", side_effect=[self.outputs[:1], self.outputs]), \
                patch("signage.display.subprocess.run") as run, self.assertLogs("signage.display", level="WARNING"):
            restored = apply_display_power(self.config, True)
            self.assertEqual(restored, ("HDMI-A-1",))
            self.assertNotIn("HDMI-A-2", run.call_args.args[0])
            restored = apply_display_power(self.config, True, restored_outputs=restored)
            self.assertEqual(restored, ("HDMI-A-1", "HDMI-A-2"))
            self.assertEqual(run.call_count, 2)
            self.assertIn("HDMI-A-2", run.call_args.args[0])


class ScheduleTests(unittest.TestCase):
    def test_default_boundaries_follow_pacific_time_in_winter_and_summer(self):
        for month, utc_wake, utc_sleep in ((1, 18, 6), (7, 17, 5)):
            with self.subTest(month=month):
                self.assertFalse(displays_on(DEFAULT_SCHEDULE, datetime(2026, month, 1, utc_wake, 29, tzinfo=timezone.utc)))
                self.assertTrue(displays_on(DEFAULT_SCHEDULE, datetime(2026, month, 1, utc_wake, 30, tzinfo=timezone.utc)))
                self.assertFalse(displays_on(DEFAULT_SCHEDULE, datetime(2026, month, 2, utc_sleep, tzinfo=timezone.utc)))

    def test_overnight_on_interval_and_disabled_schedule(self):
        schedule = {"enabled": True, "on": "21:00", "off": "06:00"}
        self.assertTrue(displays_on(schedule, datetime(2026, 12, 1, 8, tzinfo=timezone.utc)))
        self.assertFalse(displays_on(schedule, datetime(2026, 12, 1, 14, tzinfo=timezone.utc)))
        schedule["enabled"] = False
        self.assertTrue(displays_on(schedule, datetime(2026, 12, 1, 14, tzinfo=timezone.utc)))


class DesktopSetupTests(unittest.TestCase):
    def setUp(self):
        (ROOT / "output" / "tmp").mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / "output" / "tmp")
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.system_autostart = self.home / "system-autostart"
        self.system_autostart.write_text("#!/bin/sh\nstart-desktop-panel &\n")
        self.autostart = self.home / ".config/labwc/autostart"
        self.sessions = self.home / "sessions"
        self.sessions.mkdir()

    def test_existing_startup_is_preserved_backed_up_and_install_is_idempotent(self):
        self.autostart.parent.mkdir(parents=True)
        original = "#!/bin/sh\nmy-custom-app &\nswayidle -w timeout 600 'blank' &\nexit 0\n"
        self.autostart.write_text(original)
        install_autostart(self.home, self.system_autostart, merge_config=True)
        first = self.autostart.read_text()
        install_autostart(self.home, self.system_autostart, merge_config=True)
        self.assertEqual(self.autostart.read_text(), first)
        self.assertEqual(first.count(BEGIN), 1)
        self.assertIn("my-custom-app &", first)
        self.assertIn("# CBBC disabled screen blanking: swayidle", first)
        self.assertLess(first.index(BEGIN), first.index("exit 0"))
        self.assertEqual(self.autostart.with_name("autostart.before-cbbc-signage").read_text(), original)

    def test_pi_merge_mode_does_not_duplicate_system_desktop_startup(self):
        install_autostart(self.home, self.system_autostart, merge_config=True)
        self.assertNotIn("start-desktop-panel", self.autostart.read_text())

    def test_nonmerge_mode_keeps_system_desktop_startup(self):
        install_autostart(self.home, self.system_autostart, merge_config=False)
        self.assertIn("start-desktop-panel", self.autostart.read_text())

    def test_incomplete_managed_block_is_not_overwritten(self):
        self.autostart.parent.mkdir(parents=True)
        original = BEGIN + "\ncustom script"
        self.autostart.write_text(original)
        with self.assertRaises(ValueError):
            install_autostart(self.home, self.system_autostart)
        self.assertEqual(self.autostart.read_text(), original)

    def test_old_config_migration_preserves_custom_settings_and_cache_path(self):
        path = self.home / "config.json"
        config = {"cache_dir": "/var/lib/cbbc-signage", "poll_seconds": 77, "channels": {
            "food": {"output": "HDMI-1", "rotation": "right", "url": "https://example.org/custom"},
            "drinks": {"output": "DP-2"}}}
        original = json.dumps(config)
        path.write_text(original)
        self.assertTrue(migrate_config(path))
        config["channels"]["food"]["output"] = "HDMI-A-1"
        config["display_schedule"] = {"enabled": True, "on": "10:30", "off": "22:00"}
        self.assertEqual(json.loads(path.read_text()), config)
        self.assertFalse(migrate_config(path))
        self.assertEqual(path.with_name("config.json.before-cbbc-signage").read_text(), original)

    def test_existing_labwc_session_is_preferred_over_old_kiosk_session(self):
        (self.sessions / "LXDE-pi-labwc.desktop").write_text("[Desktop Entry]\nExec=/usr/bin/labwc-pi\n")
        (self.sessions / "unrelated.desktop").write_text("[Desktop Entry]\nExec=some-other-desktop\n")
        (self.home / ".dmrc").write_text("[Desktop]\nSession=cbbc-signage\n")
        self.assertEqual(find_session(self.home, self.sessions), "LXDE-pi-labwc")

    def test_rotation_upgrade_preserves_urls_and_other_settings(self):
        path = self.home / "config.json"
        config = {"poll_seconds": 77, "channels": {
            "food": {"output": "HDMI-A-1", "rotation": "normal", "viewport": [1920, 1080],
                     "url": "https://example.org/test-food", "ready_selector": "body"},
            "drinks": {"output": "HDMI-A-2", "rotation": "normal", "viewport": [2560, 1440],
                       "url": "https://example.org/test-drinks", "capture_selector": "body"}}}
        path.write_text(json.dumps(config))
        self.assertTrue(migrate_config(path, rotation="left"))
        config["channels"]["food"].update(rotation="left", viewport=[1080, 1920])
        config["channels"]["drinks"].update(rotation="left", viewport=[1440, 2560])
        config["display_schedule"] = DEFAULT_SCHEDULE
        self.assertEqual(json.loads(path.read_text()), config)
        self.assertFalse(migrate_config(path, rotation="left"))

    def test_rotation_can_return_to_landscape_without_swapping_twice(self):
        path = self.home / "config.json"
        path.write_text(json.dumps({"channels": {"food": {
            "rotation": "left", "viewport": [1080, 1920]}}}))
        self.assertTrue(migrate_config(path, rotation="normal"))
        self.assertEqual(json.loads(path.read_text())["channels"]["food"]["viewport"], [1920, 1080])
        self.assertFalse(migrate_config(path, rotation="normal"))

    def test_cli_settings_survive_upgrade_and_preserve_unrelated_values(self):
        path = self.home / "config.json"
        config = json.loads((ROOT / "config.example.json").read_text())
        config["channels"]["drinks"]["url"] = "https://example.org/custom-drinks"
        path.write_text(json.dumps(config))
        with patch("signage.common.socket.gethostname", return_value="lmt-pi-2"), redirect_stdout(io.StringIO()):
            signagectl(["rotation", "normal", "--channel", "drinks"], path)
            signagectl(["schedule", "--on", "11:00"], path)
            signagectl(["schedule", "--disable"], path)
            self.assertFalse(migrate_config(path))
            saved = json.loads(path.read_text())
            self.assertEqual(saved["display_schedule"], {"enabled": False, "on": "11:00", "off": "22:00"})
            self.assertEqual(saved["channels"]["food"], config["channels"]["food"])
            self.assertEqual(saved["channels"]["drinks"], {
                **config["channels"]["drinks"], "rotation": "normal", "viewport": [1920, 1080],
            })
            self.assertIsNone(saved["location"])
            signagectl(["schedule", "--enable"], path)
            saved["display_schedule"]["enabled"] = True
            self.assertEqual(json.loads(path.read_text()), saved)

    def test_cli_rejects_invalid_and_equal_times_without_writing(self):
        path = self.home / "config.json"
        original = (ROOT / "config.example.json").read_bytes()
        path.write_bytes(original)
        with patch("signage.common.socket.gethostname", return_value="lmt-pi-2"), redirect_stderr(io.StringIO()):
            for value in ("25:00", "9:00", "22:00"):
                with self.subTest(value=value), self.assertRaises(SystemExit):
                    signagectl(["schedule", "--on", value], path)
                self.assertEqual(path.read_bytes(), original)

    def test_missing_desktop_fails_preflight(self):
        with self.assertRaises(ValueError):
            find_session(self.home, self.sessions)

    def test_trixie_pi_desktop_is_preferred_over_bare_labwc(self):
        (self.sessions / "labwc.desktop").write_text("[Desktop Entry]\nExec=labwc\n")
        (self.sessions / "rpd-labwc.desktop").write_text("[Desktop Entry]\nExec=/usr/bin/labwc-pi\n")
        self.assertEqual(find_session(self.home, self.sessions), "rpd-labwc")


if __name__ == "__main__":
    unittest.main()
