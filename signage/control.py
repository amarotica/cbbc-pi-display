"""Inspect and change the rotation and nightly HDMI schedule on this Pi."""
import argparse
from copy import deepcopy
import json
from pathlib import Path

from signage.common import CHANNELS, load_config, validate_config
from signage.desktop_setup import replace_text, rotate_channel
from signage.display import TRANSFORMS
from signage.schedule import DEFAULT_SCHEDULE, displays_on, pacific_now

CONFIG_PATH = Path("/etc/cbbc-signage/config.json")


def print_status(config):
    schedule = config["display_schedule"]
    now = pacific_now()
    power = "on" if displays_on(schedule, now) else "off"
    enabled = "enabled" if schedule["enabled"] else "disabled"
    print(f"Daily schedule {enabled} | on {schedule['on']} | off {schedule['off']} Pacific")
    print(f"Scheduled HDMI state {power} at {now:%H:%M %Z}")
    for name, channel in config["channels"].items():
        width, height = channel["viewport"]
        print(f"{name}: {channel['output']}, {channel.get('rotation', 'normal')}, {width}x{height}")


def main(argv=None, config_path=CONFIG_PATH):
    parser = argparse.ArgumentParser(prog="signagectl", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Show the configured display settings")
    rotation = commands.add_parser("rotation", help="Set the rotation and orient the web viewport")
    rotation.add_argument("direction", choices=TRANSFORMS)
    rotation.add_argument("--channel", choices=(*CHANNELS, "both"), default="both")
    schedule = commands.add_parser("schedule", help="Set daily HDMI hours in Pacific time")
    schedule.add_argument("--on", metavar="HH:MM", help="Wake time (24-hour clock)")
    schedule.add_argument("--off", metavar="HH:MM", help="Sleep time (24-hour clock)")
    toggle = schedule.add_mutually_exclusive_group()
    toggle.add_argument("--enable", action="store_true", help="Use the saved daily hours")
    toggle.add_argument("--disable", action="store_true", help="Keep the displays on all day")
    args = parser.parse_args(argv)
    if args.command == "schedule":
        sets_time = args.on is not None or args.off is not None
        if args.disable and sets_time:
            schedule.error("--disable cannot be combined with --on or --off")
        if not (sets_time or args.enable or args.disable):
            schedule.error("specify --on, --off, --enable or --disable")
    try:
        if args.command == "status":
            config = load_config(config_path)
        else:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            validate_config(deepcopy(raw))
            if args.command == "rotation":
                selected = CHANNELS if args.channel == "both" else (args.channel,)
                for name in selected:
                    rotate_channel(raw["channels"][name], args.direction)
            else:
                hours = raw.setdefault("display_schedule", DEFAULT_SCHEDULE.copy())
                for key in ("on", "off"):
                    value = getattr(args, key)
                    if value is not None:
                        hours[key] = value
                hours["enabled"] = not args.disable
            config = validate_config(deepcopy(raw))
            replace_text(config_path, json.dumps(raw, indent=2) + "\n")
        print_status(config)
    except PermissionError as error:
        parser.exit(1, f"signagectl: {error}\nRun changes with sudo.\n")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"signagectl: {error}\n")


if __name__ == "__main__":
    main()
