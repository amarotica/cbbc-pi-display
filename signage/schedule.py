"""The daily HDMI schedule follows Pacific wall-clock time."""
from datetime import datetime
import re
from zoneinfo import ZoneInfo

TIMEZONE = "America/Los_Angeles"
DEFAULT_SCHEDULE = {"enabled": True, "on": "10:30", "off": "22:00"}


def minutes(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError(f"Use 24-hour HH:MM Pacific time, got {value!r}")
    return int(value[:2]) * 60 + int(value[3:])


def validate_schedule(schedule):
    if not isinstance(schedule, dict) or type(schedule.get("enabled")) is not bool:
        raise ValueError("display_schedule must specify enabled, on, and off")
    if minutes(schedule.get("on")) == minutes(schedule.get("off")):
        raise ValueError("Display on and off times must be different")


def pacific_now():
    return datetime.now(ZoneInfo(TIMEZONE))


def displays_on(schedule, now):
    if not schedule["enabled"]:
        return True
    here = now.astimezone(ZoneInfo(TIMEZONE))
    current = here.hour * 60 + here.minute
    on, off = minutes(schedule["on"]), minutes(schedule["off"])
    if on < off:
        return on <= current < off
    return current >= on or current < off
