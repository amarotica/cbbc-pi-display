"""Native wlroots output layout for the existing labwc desktop."""
import json
import logging
import re
import subprocess

LOG = logging.getLogger(__name__)
TRANSFORMS = {"normal": "normal", "left": "90", "inverted": "180", "right": "270"}


def output_name(name):
    """Accept the previous installer's X11 HDMI names during upgrades."""
    return re.sub(r"^HDMI-(\d+)$", r"HDMI-A-\1", name)


def parse_outputs(text):
    """Parse wlr-randr's text format (also supported by Trixie's 0.4.x)."""
    outputs = []
    current = None
    for line in text.splitlines():
        if line and not line[0].isspace():
            current = {"name": line.split()[0], "modes": []}
            outputs.append(current)
        elif current is not None:
            line = line.strip()
            mode = re.fullmatch(r"(\d+)x(\d+) px(?:, ([\d.]+) Hz)?(?: \(([^)]*)\))?", line)
            if mode:
                width, height, refresh, flags = mode.groups()
                current["modes"].append({"width": int(width), "height": int(height),
                                         "refresh": refresh, "flags": flags or ""})
            elif line.startswith("Enabled: "):
                current["enabled"] = line.removeprefix("Enabled: ") == "yes"
            elif line.startswith("Position: "):
                current["position"] = tuple(int(x) for x in line.removeprefix("Position: ").split(","))
            elif line.startswith("Transform: "):
                current["transform"] = line.removeprefix("Transform: ")
            elif line.startswith("Scale: "):
                current["scale"] = float(line.removeprefix("Scale: "))
    return outputs


def read_outputs():
    result = subprocess.run(["wlr-randr"], check=True, capture_output=True, text=True, timeout=10)
    return parse_outputs(result.stdout)


def set_output_power(config, powered):
    """Change power only on the configured connectors that need it."""
    command = ["wlopm", "--json"]
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=3)
    modes = {item["output"]: item["power-mode"] for item in json.loads(result.stdout)}
    desired = "on" if powered else "off"
    operations = []
    for channel in config["channels"].values():
        name = output_name(channel["output"])
        if name in modes and modes[name] != desired:
            operations += [f"--{desired}", name]
    if operations:
        result = subprocess.run(command + operations, check=True, capture_output=True, text=True, timeout=3)
        errors = json.loads(result.stdout)["errors"]
        if errors:
            raise ValueError(f"wlopm could not set power: {errors}")


def apply_display_power(config, powered, *, restored_outputs=None):
    if not powered:
        set_output_power(config, False)
        return None
    try:
        set_output_power(config, True)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        if restored_outputs is None:
            LOG.warning("HDMI power request failed, trying the output layout: %s", error)
    # A power request can only see outputs still exposed to that protocol.
    # Explicitly set the mode and transform on wake and on late hotplug.
    return configure_outputs(config, previously_seen=restored_outputs or ())


def configure_outputs(config, *, previously_seen=None):
    """Apply the layout and return the configured connectors with usable modes."""
    outputs = read_outputs()
    by_name = {output["name"]: output for output in outputs}
    command = ["wlr-randr"]
    usable = []
    changed = False
    x = 0
    for channel_name in ("food", "drinks"):
        channel = config["channels"][channel_name]
        output = by_name.get(output_name(channel["output"]))
        if output is None:
            continue
        modes = output["modes"]
        mode = next((m for m in modes if "current" in m["flags"]), None)
        mode = mode or next((m for m in modes if "preferred" in m["flags"]), None)
        mode = mode or (modes[0] if modes else None)
        if mode is None:
            continue
        name = output["name"]
        usable.append(name)
        transform = TRANSFORMS[channel.get("rotation", "normal")]
        changed |= (not output.get("enabled") or output.get("position") != (x, 0)
                    or output.get("transform") != transform or output.get("scale") != 1
                    or (previously_seen is not None and name not in previously_seen))
        mode_name = f"{mode['width']}x{mode['height']}"
        if mode["refresh"]:
            mode_name += f"@{mode['refresh']}Hz"
        command += ["--output", name, "--on", "--mode", mode_name,
                    "--transform", transform, "--scale", "1", "--pos", f"{x},0"]
        x += mode["height"] if transform in {"90", "270"} else mode["width"]
    if changed:
        try:
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
        except subprocess.CalledProcessError as error:
            details = (error.stderr or error.stdout or "").strip() or str(error)
            raise ValueError(f"wlr-randr could not apply the layout: {details}") from error
    return tuple(usable)
