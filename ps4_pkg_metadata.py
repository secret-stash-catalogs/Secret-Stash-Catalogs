"""Read the public metadata entries of a PS4 PKG through a bounded range reader."""

import re
import struct

CONTENT_ID = re.compile(r"[A-Z]{2}[0-9]{4}-([A-Z]{4}[0-9]{5})_[0-9]{2}-[A-Z0-9]{16}")
TITLE_ID = re.compile(r"[A-Z]{4}[0-9]{5}")
VERSION = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,3}")
BACKPORT = re.compile(r"(?<![a-z0-9])back[ _-]?port(?:ed|s)?(?![a-z0-9])", re.IGNORECASE)
# "5.05" or "11.00", not part of a longer number or a "v1.20" version.
FIRMWARE_MENTION = re.compile(r"(?<![0-9.vV])([0-9]{1,2})\.([0-9]{2})(?![0-9]|\.[0-9])")
NOT_BACKPORT = re.compile(r"(?<![a-z0-9])(?:no|not(?: a)?|non)[ _-]+back[ _-]?port\b", re.IGNORECASE)


class OutOfReach(ValueError):
    """The reader cannot reach this part of the PKG, e.g. far into a stream that ignores Range."""


def parse_sfo(data):
    if len(data) < 20 or data[:4] != b"\0PSF":
        raise ValueError("Invalid PARAM.SFO header")
    keys, values, count = struct.unpack_from("<III", data, 8)
    if not 20 + count * 16 <= keys <= values <= len(data):
        raise ValueError("Invalid PARAM.SFO table offsets")
    fields = {}
    for offset in range(20, 20 + count * 16, 16):
        key_offset, fmt, size, capacity, value_offset = struct.unpack_from("<HHIII", data, offset)
        start = values + value_offset
        key_end = data.find(b"\0", keys + key_offset, values)
        if key_end == -1 or size > capacity or start + size > len(data):
            raise ValueError("Invalid PARAM.SFO field")
        key = data[keys + key_offset:key_end].decode("ascii")
        if fmt == 0x0404 and size == 4:
            fields[key] = struct.unpack_from("<I", data, start)[0]
        elif fmt in (0x0204, 0x0004):
            fields[key] = data[start:start + size].partition(b"\0")[0].decode("utf-8", "replace")
    return fields


def firmware(value):
    if isinstance(value, int) and value >> 16:
        digits = f"{value >> 16:04x}"
        if digits.isascii() and digits.isdecimal():
            return f"{int(digits[:2])}.{digits[2:]}"
    return None


def firmware_order(value):
    return tuple(int(part) for part in value.split("."))


def backport_targets(changeinfo, app_version):
    """Firmware versions named on changeinfo lines that mention a backport, such as
    "5.05 backported by ..." or "Backport 5.05/6.72/9.00 by ..."."""
    app = firmware_order(app_version) if isinstance(app_version, str) and VERSION.fullmatch(app_version) else None
    targets = set()
    for line in changeinfo.splitlines():
        if not BACKPORT.search(line):
            continue
        for major, minor in FIRMWARE_MENTION.findall(line):
            value = f"{int(major)}.{minor}"
            # An app version on the same line ("1.20 update backported") is not a firmware.
            if firmware_order(value) != app and 1 <= int(major) <= 99:
                targets.add(value)
    return sorted(targets, key=firmware_order)


COVER_IDS = [0x1200, *range(0x1201, 0x1220)]  # icon0.png, then its localized versions
BACKGROUND_IDS = [0x1006, *range(0x1241, 0x1260), 0x1220]  # pic1.png, its localized versions, pic0.png


def read_entries(read_range, size, count, table_offset):
    entries = {}
    for entry_id, _, entry_flags, _, offset, length in struct.iter_unpack(">6I8x", read_range(table_offset, count * 32)):
        if not entry_flags & 0x80000000 and 0x438 <= offset and 0 < length <= size - offset:
            entries[entry_id] = (offset, length)
    return entries


def entry_reader(read_range, entries):
    def entry_data(ids, limit):
        for entry_id in ids:
            if entry_id in entries:
                offset, length = entries[entry_id]
                if length <= limit:
                    try:
                        data = read_range(offset, length)
                    except OutOfReach:
                        continue  # optional metadata beyond what a streaming reader keeps
                    yield data
    return entry_data


def first_png(entry_data, entries, ids):
    # Try the default and then one localized/fallback image if necessary.
    for data in entry_data([entry_id for entry_id in ids if entry_id in entries][:2], 8 * 1024 * 1024):
        if (
            len(data) >= 45
            and data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\x0dIHDR")
            and data.endswith(b"\0\0\0\0IEND\xaeB\x60\x82")
            and all(0 < n <= 8192 for n in struct.unpack_from(">II", data, 16))
        ):
            return data
    return None


def read_background(read_range, size):
    """Only the background image, for a PKG that was read before without one. None when it has none."""
    head = read_range(0, min(0x438, size))
    if head[:4] != b"\x7fCNT" or len(head) < 0x438:
        return None
    count, _, table_offset = struct.unpack_from(">III", head, 0x10)
    if not 1 <= count <= 4096 or table_offset < 0x438 or table_offset + count * 32 > size:
        return None
    entries = read_entries(read_range, size, count, table_offset)
    return first_png(entry_reader(read_range, entries), entries, BACKGROUND_IDS)


def inspect_pkg(read_range, size, filename, *, backgrounds=False):
    # Offsets and entry IDs follow the LibOrbisPkg PS4 PKG format.
    head = read_range(0, min(0x438, size))
    if head[:4] != b"\x7fCNT":
        return {"status": "not-ps4"}, {}
    if len(head) < 0x438:
        return {"status": "invalid-header"}, {}

    count, _, table_offset = struct.unpack_from(">III", head, 0x10)
    content_id = head[0x40:0x70].partition(b"\0")[0].decode("ascii", "replace")
    drm_type, content_type, flags = struct.unpack_from(">III", head, 0x70)
    iro_tag = struct.unpack_from(">I", head, 0x98)[0]
    result = {
        "header": {
            "content_id": content_id,
            "drm_type": drm_type,
            "content_type": content_type,
            "content_flags": flags,
            "iro_tag": iro_tag,
            "package_size": struct.unpack_from(">Q", head, 0x430)[0],
        },
    }
    if not 1 <= count <= 4096 or table_offset < 0x438 or table_offset + count * 32 > size:
        return dict(result, status="invalid-entry-table"), {}
    entries = read_entries(read_range, size, count, table_offset)
    entry_data = entry_reader(read_range, entries)

    sfo_data = next(entry_data([0x1000], 1024 * 1024), b"")
    if sfo_data:
        try:
            result["param_sfo"] = parse_sfo(sfo_data)
        except ValueError:
            result["sfo_status"] = "invalid"
    sfo = result.get("param_sfo", {})
    system = sfo.get("SYSTEM_VER")
    sdk_match = re.search(r"(?:^|,)\s*sdk_ver=([0-9a-f]{8})(?=,|$)", str(sfo.get("PUBTOOLINFO", "")), re.I)
    sdk = int(sdk_match[1], 16) if sdk_match else 0
    result["system_firmware"] = firmware(system)
    result["sdk_firmware"] = firmware(sdk)
    evidence = []
    # Retail packages often carry a SYSTEM_VER above their SDK, so this is recorded but is not enough on its own.
    if result["sdk_firmware"] and result["system_firmware"] and sdk >> 16 < system >> 16:
        evidence.append("sdk_below_system_ver")
    if BACKPORT.search(NOT_BACKPORT.sub("", filename.rsplit("/", 1)[-1])):
        evidence.append("filename")
    changeinfo = NOT_BACKPORT.sub("", next(entry_data([0x1260], 64 * 1024), b"").decode("utf-8", "replace"))
    if BACKPORT.search(changeinfo):
        evidence.append("changeinfo")
        targets = backport_targets(changeinfo, sfo.get("APP_VER"))
        if targets:
            result["backport_targets"] = targets
    if evidence:
        result["backport_evidence"] = evidence
    found = [fw for fw in (result["system_firmware"], result["sdk_firmware"]) if fw]
    if "filename" in evidence or "changeinfo" in evidence:
        # A backport patches the SDK down but may leave SYSTEM_VER, e.g. "5.05 backported" with SYSTEM_VER 6.00.
        result["min_fw"] = min(found, key=firmware_order, default=None)
    else:
        # SYSTEM_VER is what an unmodified package asks for, even when it was built with an older SDK.
        result["min_fw"] = next(iter(found), None)

    images = {"cover": first_png(entry_data, entries, COVER_IDS)}
    if backgrounds:
        # Backgrounds are 1 to 8 MB each; at Archive.org's speed per connection they cost more than the rest.
        images["background"] = first_png(entry_data, entries, BACKGROUND_IDS)
    images = {role: data for role, data in images.items() if data}
    return result, images
