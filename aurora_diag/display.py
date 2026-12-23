# SPDX-License-Identifier: MIT
"""Display bits: the notch, brightness, connector reprobe, Mutter power save.

The notch: appledrm starts with the boot loader's choice
(/chosen/aurora,show-notch) and offers the setting as the "notch" file of the
built-in panel's connector, which takes effect at once. The file is there
only on panels with notch rows.
"""

import math
import os
import re
import shutil
import subprocess

from . import control, edid, log, sysfs

NO_NOTCH_FILE = "the built-in panel has no notch setting that can be changed at run time"


def connectors():
    out = []
    base = "/sys/class/drm"
    for c in sysfs.listdir(base):
        if c.startswith("card") and "-" in c:
            d = base + "/" + c
            out.append({"name": c, "status": sysfs.read(d + "/status"),
                        "enabled": sysfs.read(d + "/enabled"), "dpms": sysfs.read(d + "/dpms"),
                        "modes": (sysfs.read(d + "/modes") or "").splitlines()})
    return out


def status_connectors():
    """Join sysfs to a single KMS snapshot per card, without exporting EDID blobs."""
    from . import kms, probe

    rows = connectors()
    cards = {}
    for row in rows:
        card, name = row["name"].split("-", 1)
        if not re.fullmatch(r"card\d+", card):
            continue
        if card not in cards:
            state, error = probe.timed(kms.card_state, 3, "/dev/dri/" + card)
            cards[card] = {"error": error} if error else state
        state = cards[card]
        conn = next((c for c in state.get("connectors", []) if c.get("name") == name), None)
        if not conn:
            row["kms_error"] = state.get("error") or "connector unavailable"
            continue
        props = conn["props"]
        row["color_properties"] = {
            k: props[k] for k in ("Colorspace", "max bpc", "HDR_OUTPUT_METADATA", "PQ_REFERENCE_LUMINANCE")
            if k in props
        }
        if "HDR_OUTPUT_METADATA" in props:
            row["hdr_output_metadata"] = conn.get("hdr_output_metadata")
    return rows


def wayland_color():
    """Report registry versions only. Never log output names or session details."""
    if sysfs.ROOT != "/" or not os.environ.get("WAYLAND_DISPLAY"):
        return {"error": "no Wayland session"}
    try:
        result = subprocess.run(["wayland-info"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, errors="replace", timeout=3, env=dict(os.environ, LC_ALL="C"))
    except FileNotFoundError:
        return {"error": "wayland-info is not installed (wayland-utils)"}
    except subprocess.TimeoutExpired:
        return {"error": "wayland-info timed out"}
    except OSError:
        return {"error": "cannot run wayland-info"}
    interfaces = dict(re.findall(r"^interface:\s*'([a-zA-Z0-9_]+)',\s*version:\s*(\d{1,10})\b",
                                 result.stdout, re.MULTILINE))
    if result.returncode or not interfaces:
        return {"error": "Wayland registry unavailable"}
    return {name: int(interfaces.get(name, 0)) for name in ("wp_color_manager_v1", "xx_color_manager_v4")}


def internal():
    return next((c for c in connectors() if "eDP" in c["name"]), None)


def _edid_summary(parsed):
    if not parsed:
        return None
    if "error" in parsed:
        return {"error": parsed["error"]}
    out = {
        "manufacturer": parsed.get("manufacturer"),
        "product_code": parsed.get("product_code"),
        "vrr_hint": bool(parsed.get("vrr_hint")),
        "hdr": bool(parsed.get("hdr")),
    }
    for k in ("name", "preferred", "range_vertical_Hz", "hdmi_vrr_Hz",
              "freesync_Hz", "adaptive_sync", "hdr_static_metadata"):
        if k in parsed:
            out[k] = parsed[k]
    return out


def external_connectors():
    """Non-internal DRM connectors (HDMI-*, DP-*, etc.) with status, modes,
    and a redacted EDID summary (never serial numbers)."""
    out = []
    for c in connectors():
        short = c["name"].split("-", 1)[1] if "-" in c["name"] else c["name"]
        if short.startswith(("eDP", "DSI")):
            continue
        blob = edid.edid_file("/sys/class/drm/%s/edid" % c["name"])
        parsed = edid.edid(blob) if blob else None
        rec = dict(c)
        rec["connector"] = short
        rec["edid"] = _edid_summary(parsed)
        out.append(rec)
    return out


def reprobe(name):
    """Ask DRM to detect a connector again (writes 'detect' to its status;
    that clears any forced state rather than setting one)."""
    if (not isinstance(name, str) or not re.fullmatch(r"card\d+-[^/\0]+", name)
            or name not in sysfs.listdir("/sys/class/drm")):
        raise control.Refused("no connector %s" % name)
    path = "/sys/class/drm/%s/status" % name
    if not sysfs.exists(path):
        raise control.Refused("no connector %s" % name)
    sysfs.write(path, "detect")
    log.event("action", what="drm reprobe", connector=name)


def notch_status():
    c = internal()
    path = "/sys/class/drm/%s/notch" % c["name"] if c else None
    state = sysfs.read(path) if path else None
    return {"connector": c["name"] if c else None, "path": path if state else None, "notch": state,
            "modes": c["modes"][:3] if c else [],
            "note": "`aurora-diag set %s shown` (or hidden) changes it at once" % path if state else NO_NOTCH_FILE}


def refuse_notch(state):
    """`display notch on|off` wrote a module parameter that is gone."""
    path = notch_status()["path"]
    raise control.Refused("`display notch %s` is replaced by `aurora-diag set %s %s`" % (
        state, path, "shown" if state == "on" else "hidden") if path else NO_NOTCH_FILE)


def brightness_path():
    base = "/sys/class/backlight"
    for b in sysfs.listdir(base):
        return base + "/" + b
    return None


def set_brightness(machine, value, allow_unknown=False):
    d = brightness_path()
    if not d:
        raise control.Refused("no backlight device")
    mx = sysfs.read_int(d + "/max_brightness")
    if mx is None or mx <= 0:
        raise control.Refused("invalid max_brightness for %s" % d)
    if isinstance(value, bool):
        raise control.Refused("invalid brightness value: %r" % (value,))
    v = str(value).strip()
    if v.endswith("%"):
        try:
            pct = float(v[:-1])
        except ValueError:
            raise control.Refused("invalid brightness value: %r" % (value,))
        if not math.isfinite(pct):
            raise control.Refused("invalid brightness value: %r" % (value,))
        if not 0.0 <= pct <= 100.0:
            raise control.Refused("brightness must be 0..100%%")
        n = round(mx * pct / 100.0)
    else:
        try:
            n = int(v)
        except ValueError:
            raise control.Refused("invalid brightness value: %r" % (value,))
    if not 0 <= n <= mx:
        raise control.Refused("brightness must be 0..%d" % mx)
    return control.apply_sysfs(d + "/brightness", n, machine, allow_unknown)


# -- Mutter power save (the session's DPMS) ----------------------------------

MUTTER = ["--dest", "org.gnome.Mutter.DisplayConfig", "--object-path", "/org/gnome/Mutter/DisplayConfig"]


def _gdbus(*args):
    if not shutil.which("gdbus"):
        raise control.Refused("gdbus is not installed")
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        raise control.Refused("no session bus: run this as the desktop user inside their session")
    try:
        r = subprocess.run(["gdbus", "call", "--session"] + MUTTER + list(args),
                           capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        raise control.Refused("gdbus failed: %s" % e)
    if r.returncode != 0:
        raise control.Refused("gdbus failed: %s" % r.stderr.strip())
    return r.stdout.strip()


def power_save_get():
    out = _gdbus("--method", "org.freedesktop.DBus.Properties.Get", "org.gnome.Mutter.DisplayConfig", "PowerSaveMode")
    m = re.search(r"<(?:(?:u?int(?:16|32|64)|byte)\s+)?(-?\d+)>", out)
    if not m:
        m = re.search(r"(?<![A-Za-z0-9_])(-?\d+)(?![A-Za-z0-9_])", out)
    return int(m.group(1)) if m else None


def _restore_mutter(e):
    raw = e.get("restore")
    try:
        if isinstance(raw, bool):
            raise ValueError("bool")
        val = int(raw)
    except (TypeError, ValueError):
        raise control.Refused("invalid saved PowerSaveMode: %r" % (raw,))
    if val not in (0, 1, 2, 3):
        raise control.Refused("invalid saved PowerSaveMode: %r" % (raw,))
    _gdbus("--method", "org.freedesktop.DBus.Properties.Set", "org.gnome.Mutter.DisplayConfig",
           "PowerSaveMode", "<int32 %d>" % val)


control.register_restorer("mutter", _restore_mutter)


def power_save_set(mode):
    if isinstance(mode, bool) or not isinstance(mode, int) or mode not in (0, 1, 2, 3):
        raise control.Refused("PowerSaveMode is 0 (on), 1 (standby), 2 (suspend) or 3 (off)")
    before = power_save_get()
    if before is None or before not in (0, 1, 2, 3):
        raise control.Refused("cannot read current PowerSaveMode, so a change could not be undone")
    _gdbus("--method", "org.freedesktop.DBus.Properties.Set", "org.gnome.Mutter.DisplayConfig",
           "PowerSaveMode", "<int32 %d>" % mode)
    control._record("mutter", "mutter:PowerSaveMode", str(before), str(mode))
    after = power_save_get()
    log.event("set", kind="mutter", path="PowerSaveMode", original=before, new=mode, readback=after)
    return {"original": before, "new": mode, "readback": after}
