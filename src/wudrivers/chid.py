"""Computer hardware IDs (CHIDs), the GUIDs Windows derives from a machine's SMBIOS strings.

Windows Update publishes a maker's driver bundle for one of these IDs, so they are what a lookup
needs. The algorithm is Microsoft's ComputerHardwareIds one, as fwupd and systemd implement it:
a version 5 UUID over the UTF-16LE string of the chosen fields joined by '&'.
"""

import hashlib
import os
import re
import uuid

NAMESPACE = uuid.UUID("70ffd812-4c7f-4c7d-0000-000000000000")

# Field names as fwupd's `fwupdtool hwids` and `ubuntu/stubble`'s `hwids.py` print them
FIELDS = (
    "Manufacturer", "Family", "ProductName", "ProductSku", "BaseboardManufacturer",
    "BaseboardProduct", "BiosVendor", "BiosVersion", "BiosMajorRelease", "BiosMinorRelease",
    "EnclosureKind", "EDID",
)

# HardwareID-0 to HardwareID-14, most specific first
TYPES = (
    ("Manufacturer", "Family", "ProductName", "ProductSku", "BiosVendor", "BiosVersion", "BiosMajorRelease", "BiosMinorRelease"),
    ("Manufacturer", "Family", "ProductName", "BiosVendor", "BiosVersion", "BiosMajorRelease", "BiosMinorRelease"),
    ("Manufacturer", "ProductName", "BiosVendor", "BiosVersion", "BiosMajorRelease", "BiosMinorRelease"),
    ("Manufacturer", "Family", "ProductName", "ProductSku", "BaseboardManufacturer", "BaseboardProduct"),
    ("Manufacturer", "Family", "ProductName", "ProductSku"),
    ("Manufacturer", "Family", "ProductName"),
    ("Manufacturer", "ProductSku", "BaseboardManufacturer", "BaseboardProduct"),
    ("Manufacturer", "ProductSku"),
    ("Manufacturer", "ProductName", "BaseboardManufacturer", "BaseboardProduct"),
    ("Manufacturer", "ProductName"),
    ("Manufacturer", "Family", "BaseboardManufacturer", "BaseboardProduct"),
    ("Manufacturer", "Family"),
    ("Manufacturer", "EnclosureKind"),
    ("Manufacturer", "BaseboardManufacturer", "BaseboardProduct"),
    ("Manufacturer",),
)

# HardwareID-15 to HardwareID-17: systemd-stub / stubble EDID panel extensions
EDID_TYPES = (
    ("Manufacturer", "Family", "ProductName", "EDID"),
    ("Manufacturer", "Family", "EDID"),
    ("Manufacturer", "ProductSku", "EDID"),
)

ALL_TYPES = TYPES + EDID_TYPES

STUBBLE_INFO_FIELDS = (
    "Manufacturer",
    "Family",
    "ProductName",
    "ProductSku",
    "BaseboardManufacturer",
    "BaseboardProduct",
    "EDID",
)

EDID_FIXED_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"

# /sys/class/dmi/id files for each field. chassis_type is decimal there and bios_release is "major.minor".
SYSFS = {
    "Manufacturer": "sys_vendor", "Family": "product_family", "ProductName": "product_name",
    "ProductSku": "product_sku", "BaseboardManufacturer": "board_vendor", "BaseboardProduct": "board_name",
    "BiosVendor": "bios_vendor", "BiosVersion": "bios_version", "EnclosureKind": "chassis_type",
}


def normalise(fields):
    """Strip the strings and write the numeric fields as Windows hashes them: the BIOS release numbers,
    which SMBIOS and fwupd give in decimal, as two hex digits, and the enclosure kind in lowercase hex."""
    out = {}
    for key, value in fields.items():
        value = "" if value is None else str(value).strip()
        if not value:
            continue
        if key in ("BiosMajorRelease", "BiosMinorRelease"):
            value = format(int(value, 0), "02x")
        elif key == "EnclosureKind":
            value = value.lower().removeprefix("0x")
        out[key] = value
    return out


def chid(values):
    data = "&".join(values).encode("utf-16-le")
    digest = bytearray(hashlib.sha1(NAMESPACE.bytes + data).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def parse_edid(blob):
    """Decode a raw EDID blob into the 7-character panel ID used by systemd-stub and stubble."""
    if not blob or len(blob) < 128 or blob[:8] != EDID_FIXED_HEADER:
        return None
    manuf_id = int.from_bytes(blob[8:10], byteorder="big")
    chars = ["", "", ""]
    for i in range(3):
        letter = (manuf_id >> (5 * i)) & 0x1F
        if not 1 <= letter <= 26:
            return None
        chars[2 - i] = chr(letter + ord("A") - 1)
    product_code = int.from_bytes(blob[10:12], byteorder="little")
    return f"{''.join(chars)}{product_code:04x}"


def edid_from_sysfs(drm_root="/sys/class/drm"):
    """Read the internal panel EDID ID from DRM sysfs, falling back to a single connected panel."""
    if not os.path.isdir(drm_root):
        return None
    internal, all_panels = [], []
    for entry in sorted(os.listdir(drm_root)):
        edid_path = os.path.join(drm_root, entry, "edid")
        try:
            with open(edid_path, "rb") as f:
                panel_id = parse_edid(f.read())
        except OSError:
            continue
        if not panel_id:
            continue
        if "-eDP-" in entry or "-DSI-" in entry:
            internal.append(panel_id)
        all_panels.append(panel_id)
    for candidates in (internal, all_panels):
        unique = list(dict.fromkeys(candidates))
        if len(unique) == 1:
            return unique[0]
    return None


def chids(fields, *, include_edid=False):
    """[(type number, CHID)] for every type whose fields are all known, most specific first."""
    fields = normalise(fields)
    types = ALL_TYPES if include_edid else TYPES
    return [(n, chid([fields[k] for k in keys])) for n, keys in enumerate(types) if all(k in fields for k in keys)]


def from_sysfs(root="/sys/class/dmi/id", *, include_edid=False, drm_root="/sys/class/drm"):
    """This machine's fields from the kernel's SMBIOS (and optionally DRM EDID) exports."""
    fields = {}
    for key, name in SYSFS.items():
        try:
            with open(os.path.join(root, name)) as f:
                fields[key] = f.read().strip()
        except OSError:
            pass
    if fields.get("EnclosureKind", "").isdigit():
        fields["EnclosureKind"] = format(int(fields["EnclosureKind"]), "x")
    try:
        with open(os.path.join(root, "bios_release")) as f:
            major, _, minor = f.read().strip().partition(".")
        fields["BiosMajorRelease"], fields["BiosMinorRelease"] = major, minor
    except OSError:
        pass
    if include_edid:
        panel_id = edid_from_sysfs(drm_root)
        if panel_id:
            fields["EDID"] = panel_id
    return fields


def from_text(text):
    """Fields and listed CHIDs from `fwupdtool hwids` or `stubble/hwids/hwids.py` output."""
    fields, listed = {}, []
    for line in text.splitlines():
        m = re.match(r"\s*(\w+):\s*(.*?)\s*$", line)
        if m and m.group(1) in FIELDS:
            value = m.group(2)
            if value and value != "None":
                fields[m.group(1)] = value
        g = re.match(r"\s*\{?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\}?", line)
        if g:
            listed.append(g.group(1).lower())
    return fields, listed


def format_stubble(fields):
    """Format SMBIOS/EDID fields and CHIDs #3-#17 in ubuntu/stubble hwids/txt format."""
    norm = normalise(fields)
    lines = ["Computer Information", "--------------------"]
    for key in STUBBLE_INFO_FIELDS:
        if key in norm:
            lines.append(f"{key}: {norm[key]}")
    lines += ["Hardware IDs", "------------"]
    for n, guid in chids(norm, include_edid=True):
        if n < 3:
            continue
        lines.append(f"{{{guid}}}   <- " + " + ".join(ALL_TYPES[n]))
    return "\n".join(lines) + "\n"
