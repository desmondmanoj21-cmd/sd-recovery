#!/usr/bin/env python3
"""
device_select.py — Find, choose and validate the device to recover from.

WHY THIS EXISTS
Every tool in this kit used to take a hardcoded path like /dev/rdisk6s1.
That number is not stable. It depends on what else is plugged in and it
changes between reboots and even between reinsertions of the same card.
Pointing a scanner at the wrong device wastes hours; pointing a scanner at
the WRONG wrong device means reading your own boot disk.

So instead of trusting a number, this module asks the operating system
what is actually attached right now, and either uses what you named or
shows you a list to pick from.

WHAT IT PROVIDES
    list_devices()          every disk and partition currently attached
    resolve_device(...)     turn a user argument (or nothing) into a path
    add_device_arguments()  the shared command-line flags

ACCEPTED FORMS
All of these resolve to the same device, so you can type whichever you
remember:

    /dev/rdisk6s1     full path
    /dev/disk6s1      buffered path (converted to raw on macOS)
    disk6s1           bare identifier
    6s1               number plus partition
    6                 just the number, first partition chosen for you
    (nothing)         interactive picker

The 6 above is only an example, not a value to copy. Numbers are handed out
in the order devices are attached, so yours will differ, and the same card
can come back as a different number after a reboot or a replug. That churn
is the whole reason this module exists.

SAFETY
  - The disk your operating system booted from is refused by default.
    --allow-system-disk overrides that, deliberately and loudly.
  - Mounted volumes produce a warning, because the kernel may be caching
    writes that make a raw read inconsistent.
  - Nothing here ever opens a device for writing.

Standard library only. macOS and Linux.
"""

import os
import subprocess
import sys

__all__ = [
    "list_devices", "resolve_device", "add_device_arguments",
    "describe_device", "DeviceError",
]

SECTOR = 512

# Filesystems a camera card is plausibly formatted with.
CARD_FILESYSTEMS = {"exfat", "fat32", "fat16", "fat12", "msdos", "vfat", "fat"}

# Content/type strings that indicate a partition rather than a whole disk.
SYSTEM_CONTENT_HINTS = {"apfs", "apple_apfs", "apple_hfs", "apple_boot", "efi"}


class DeviceError(Exception):
    """Raised when a device cannot be found, resolved, or safely used."""


# --------------------------------------------------------------------------
# Platform probing
# --------------------------------------------------------------------------

def _run(cmd, timeout=20):
    """Run a command and return stdout bytes, or None if it failed."""
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _macos_plist(cmd):
    import plistlib
    raw = _run(cmd)
    if not raw:
        return None
    try:
        return plistlib.loads(raw)
    except Exception:
        return None


def _macos_boot_disk():
    """Return the whole-disk identifier the running system booted from."""
    info = _macos_plist(["diskutil", "info", "-plist", "/"])
    if not info:
        return None
    return info.get("ParentWholeDisk") or info.get("DeviceIdentifier")


def _macos_devices():
    listing = _macos_plist(["diskutil", "list", "-plist"])
    if not listing:
        return []

    boot_disk = _macos_boot_disk()
    devices = []

    for disk in listing.get("AllDisksAndPartitions", []):
        whole_id = disk.get("DeviceIdentifier")
        if not whole_id:
            continue

        info = _macos_plist(["diskutil", "info", "-plist", whole_id]) or {}
        internal = bool(info.get("Internal", False))
        removable = bool(info.get("RemovableMediaOrExternalDevice",
                                  info.get("Ejectable", False)))
        protocol = info.get("BusProtocol") or ""
        media = info.get("MediaName") or ""

        devices.append({
            "id": whole_id,
            "path": "/dev/" + whole_id,
            "raw_path": "/dev/r" + whole_id,
            "is_whole": True,
            "parent": None,
            "size": disk.get("Size") or info.get("TotalSize") or 0,
            "filesystem": "",
            "content": disk.get("Content") or "",
            "label": media,
            "mountpoint": "",
            "internal": internal,
            "removable": removable,
            "protocol": protocol,
            "is_boot": (whole_id == boot_disk),
        })

        partitions = list(disk.get("Partitions") or [])
        partitions += list(disk.get("APFSVolumes") or [])

        for part in partitions:
            part_id = part.get("DeviceIdentifier")
            if not part_id:
                continue
            pinfo = _macos_plist(["diskutil", "info", "-plist", part_id]) or {}
            devices.append({
                "id": part_id,
                "path": "/dev/" + part_id,
                "raw_path": "/dev/r" + part_id,
                "is_whole": False,
                "parent": whole_id,
                "size": part.get("Size") or pinfo.get("TotalSize") or 0,
                "filesystem": (pinfo.get("FilesystemName")
                               or pinfo.get("FilesystemType") or ""),
                "content": part.get("Content") or "",
                "label": part.get("VolumeName") or "",
                "mountpoint": part.get("MountPoint") or pinfo.get("MountPoint") or "",
                "internal": internal,
                "removable": removable,
                "protocol": protocol,
                "is_boot": (whole_id == boot_disk),
            })

    return devices


def _linux_boot_source():
    raw = _run(["findmnt", "-n", "-o", "SOURCE", "/"])
    if not raw:
        return None
    return raw.decode("utf-8", "replace").strip()


def _linux_devices():
    import json

    raw = _run([
        "lsblk", "-J", "-b", "-p", "-o",
        "NAME,PATH,SIZE,TYPE,FSTYPE,MOUNTPOINT,LABEL,MODEL,RM,PKNAME",
    ])
    if not raw:
        return []
    try:
        tree = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return []

    boot_source = _linux_boot_source()
    devices = []

    def walk(node, parent_id, parent_removable):
        path = node.get("path") or node.get("name") or ""
        node_id = os.path.basename(path)
        node_type = node.get("type") or ""
        removable = bool(node.get("rm")) or parent_removable
        is_whole = node_type == "disk"

        devices.append({
            "id": node_id,
            "path": path,
            "raw_path": path,               # Linux has no separate raw node
            "is_whole": is_whole,
            "parent": parent_id,
            "size": int(node.get("size") or 0),
            "filesystem": node.get("fstype") or "",
            "content": node_type,
            "label": node.get("label") or node.get("model") or "",
            "mountpoint": node.get("mountpoint") or "",
            "internal": not removable,
            "removable": removable,
            "protocol": "",
            "is_boot": bool(boot_source and (
                path == boot_source or node.get("mountpoint") == "/")),
        })

        for child in node.get("children") or []:
            walk(child, node_id if is_whole else parent_id, removable)

    for node in tree.get("blockdevices", []):
        walk(node, None, False)

    # Propagate "this whole disk holds the running system" up from partitions.
    boot_parents = {d["parent"] for d in devices if d["is_boot"] and d["parent"]}
    for d in devices:
        if d["id"] in boot_parents:
            d["is_boot"] = True
        if d["parent"] in boot_parents:
            d["is_boot"] = True

    return devices


def list_devices():
    """
    Every block device currently attached, as a list of dicts.

    Returns an empty list if the platform tools aren't available, in which
    case callers should fall back to requiring an explicit path.
    """
    if sys.platform == "darwin":
        return _macos_devices()
    if sys.platform.startswith("linux"):
        return _linux_devices()
    return []


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

def _human_size(n):
    if not n:
        return "unknown"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return f"{n:,.1f} TB"


def describe_device(dev):
    """A single readable line for one device."""
    kind = "whole disk" if dev["is_whole"] else "partition"
    bits = [f"{_human_size(dev['size']):>10}", f"{kind:<11}"]

    fs = dev["filesystem"] or dev["content"] or ""
    bits.append(f"{fs[:16]:<16}")

    tag = "internal" if dev["internal"] else "external"
    bits.append(f"{tag:<8}")

    trailing = []
    if dev["label"]:
        trailing.append(dev["label"])
    if dev["mountpoint"]:
        trailing.append(f"mounted at {dev['mountpoint']}")
    if dev["is_boot"]:
        trailing.append("SYSTEM DISK")

    line = "  ".join(bits)
    if trailing:
        line += "  " + " — ".join(trailing)
    return line


def _looks_like_a_card(dev):
    """Heuristic: does this look like a camera card rather than a system disk?"""
    if dev["is_boot"] or dev["internal"]:
        return False
    fs = (dev["filesystem"] or "").lower()
    content = (dev["content"] or "").lower()
    if fs in CARD_FILESYSTEMS:
        return True
    # MBR type 0x07 is reported as Windows_NTFS but is also used for exFAT,
    # which is exactly the ambiguity fs_identify.py exists to settle.
    if "windows" in content or "microsoft" in content or "fat" in content:
        return True
    return False


# --------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------

def _normalise_token(token):
    """
    Turn any of 6, 6s1, disk6, disk6s1, /dev/disk6s1, /dev/rdisk6s1 into a
    bare identifier like disk6s1. Returns None if it isn't that shape.

    The 6 is illustrative — this accepts whatever number the user actually
    has, and the caller then checks it against the devices really attached.
    """
    t = token.strip()
    if t.startswith("/dev/"):
        t = t[len("/dev/"):]
    if t.startswith("r") and t[1:].startswith("disk"):
        t = t[1:]
    if t.startswith("disk"):
        return t
    # Bare "6" or "6s1"
    head = t.split("s", 1)[0]
    if head.isdigit():
        return "disk" + t
    return None


def _candidates_for(identifier, devices):
    return [d for d in devices if d["id"] == identifier]


def _to_raw(path):
    """On macOS prefer the raw character device — far faster for big reads."""
    if sys.platform != "darwin":
        return path
    base = os.path.basename(path)
    if base.startswith("r"):
        return path
    return os.path.join(os.path.dirname(path) or "/dev", "r" + base)


def _first_partition_of(whole_id, devices):
    parts = [d for d in devices if d["parent"] == whole_id and not d["is_whole"]]
    parts.sort(key=lambda d: d["id"])
    return parts[0] if parts else None


def _confirm(prompt):
    if not sys.stdin or not sys.stdin.isatty():
        return False
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _pick_interactively(devices, role):
    """Show a numbered menu and return the chosen device dict."""
    if not sys.stdin or not sys.stdin.isatty():
        raise DeviceError(
            "No device given and this isn't an interactive terminal, so there "
            "is no way to show you a list.\n"
            "Name the device on the command line instead. Numbers differ per "
            "machine, so check yours with:\n"
            + ("    diskutil list" if sys.platform == "darwin" else "    lsblk"))

    if role == "whole":
        shown = [d for d in devices if d["is_whole"]]
        wanted = "whole disks"
    elif role == "partition":
        shown = [d for d in devices if not d["is_whole"]]
        wanted = "partitions"
    else:
        shown = list(devices)
        wanted = "devices"

    shown = [d for d in shown if not d["is_boot"]] + [d for d in shown if d["is_boot"]]

    if not shown:
        raise DeviceError(f"No {wanted} found. Is the card actually plugged in?")

    print()
    print("=" * 78)
    print(f"ATTACHED {wanted.upper()}")
    print("=" * 78)
    print("  Pick by number. Match your card by SIZE and FORMAT together —")
    print("  a camera card is exFAT or FAT32 and its size matches the label.")
    print("  These identifiers are assigned in attachment order, so they are")
    print("  not stable: expect different ones next time.")
    print()

    suggested = None
    for n, dev in enumerate(shown, 1):
        marker = " "
        if _looks_like_a_card(dev):
            marker = "*"
            if suggested is None:
                suggested = n
        elif dev["is_boot"]:
            marker = "!"
        print(f" {marker}{n:>3}.  {dev['id']:<12} {describe_device(dev)}")

    print()
    if suggested:
        print("  * = looks like a removable camera card")
    if any(d["is_boot"] for d in shown):
        print("  ! = the disk this computer booted from. Do not pick this one")
        print("      unless you are certain you are recovering from it.")
    print()

    default = str(suggested) if suggested else ""
    prompt = f"  Device number{f' [{default}]' if default else ''}, or q to quit: "

    while True:
        try:
            answer = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise DeviceError("Cancelled.")

        if answer.lower() in ("q", "quit", "exit"):
            raise DeviceError("Cancelled.")
        if not answer and default:
            answer = default
        if answer.isdigit() and 1 <= int(answer) <= len(shown):
            return shown[int(answer) - 1]
        print("  Not a valid number. Try again, or q to quit.")


def _safety_gate(dev, allow_system, quiet=False):
    """Refuse the boot disk unless explicitly permitted; warn if mounted."""
    if dev["is_boot"] and not allow_system:
        raise DeviceError(
            f"{dev['path']} is on the disk this computer booted from.\n"
            "Refusing by default — scanning it is almost never what you want,\n"
            "and it is the classic way to spend hours reading the wrong drive.\n"
            "If you really do mean to recover from it, re-run with "
            "--allow-system-disk.")

    if not dev["mountpoint"] or quiet:
        return

    print(f"  ⚠️  {dev['id']} is mounted at {dev['mountpoint']}.")
    print("      Reading a mounted volume can give inconsistent results.")

    if dev["is_boot"]:
        # Never tell someone to unmount the disk they are running from.
        print("      This is the running system, so it cannot be unmounted.")
        print("      Expect the filesystem to change underneath you as you read.")
    elif sys.platform == "darwin":
        parent = dev["parent"] or dev["id"]
        print("      Unmount it first (the card stays plugged in):")
        print(f"          diskutil unmountDisk /dev/{parent}")
    else:
        print(f"      Unmount it first:  sudo umount {dev['mountpoint']}")
    print()


def resolve_device(argument=None, role="any", allow_system=False,
                   prefer_raw=True, quiet=False):
    """
    Turn a user argument (or None) into a device path to open.

    role     "partition"  the tool wants a filesystem  (e.g. disk6s1)
             "whole"      the tool wants the whole card (e.g. disk6)
             "any"        either is fine
    Returns the path as a string. Raises DeviceError on refusal.
    """
    devices = list_devices()

    # --- An explicit path that already exists wins outright. -------------
    if argument:
        expanded = os.path.expanduser(argument)
        if os.path.exists(expanded):
            match = None
            base = os.path.basename(expanded)
            wanted_id = base[1:] if base.startswith("rdisk") else base
            for d in devices:
                if d["id"] == wanted_id:
                    match = d
                    break
            if match:
                _safety_gate(match, allow_system, quiet)
            path = _to_raw(expanded) if prefer_raw else expanded
            if not os.path.exists(path):
                path = expanded
            return path

        # --- Shorthand like "6", "disk6s1" ------------------------------
        identifier = _normalise_token(argument)
        if identifier:
            found = _candidates_for(identifier, devices)
            if found:
                dev = found[0]
                if role == "partition" and dev["is_whole"]:
                    part = _first_partition_of(dev["id"], devices)
                    if part:
                        if not quiet:
                            print(f"  {dev['id']} is a whole disk; this tool wants a "
                                  f"partition — using {part['id']}.")
                        dev = part
                _safety_gate(dev, allow_system, quiet)
                return _to_raw(dev["path"]) if prefer_raw else dev["path"]

            guess = "/dev/" + identifier
            if os.path.exists(guess):
                return _to_raw(guess) if prefer_raw else guess

        raise DeviceError(
            f"'{argument}' is not a device I can find.\n"
            "Run the tool with no device argument to pick from a list, or "
            "check the name with:\n"
            + ("    diskutil list" if sys.platform == "darwin" else "    lsblk"))

    # --- Nothing given: pick interactively -------------------------------
    if not devices:
        raise DeviceError(
            "Could not enumerate attached devices on this platform.\n"
            "Name the device on the command line instead. Check yours with:\n"
            + ("    diskutil list" if sys.platform == "darwin" else "    lsblk"))

    dev = _pick_interactively(devices, role)

    if role == "partition" and dev["is_whole"]:
        part = _first_partition_of(dev["id"], devices)
        if part:
            print(f"\n  This tool reads a filesystem, so using {part['id']} "
                  f"(the partition on {dev['id']}).")
            dev = part
    elif role == "whole" and not dev["is_whole"] and dev["parent"]:
        parent = _candidates_for(dev["parent"], devices)
        if parent:
            print(f"\n  This tool scans the whole card, so using {dev['parent']} "
                  f"rather than the partition.")
            dev = parent[0]

    print()
    _safety_gate(dev, allow_system, quiet)

    path = _to_raw(dev["path"]) if prefer_raw else dev["path"]
    if not quiet:
        print(f"  Using {path}  ({_human_size(dev['size'])})")
        print()
    return path


# --------------------------------------------------------------------------
# Shared command-line handling
# --------------------------------------------------------------------------

def add_device_arguments(argv=None):
    """
    Pull the device-related flags out of argv.

    Returns (positional_args, options_dict) where options_dict has:
        allow_system  bool
        list_only     bool   (--list-devices was given)
    Flags are removed from the returned positional list.
    """
    argv = list(sys.argv[1:] if argv is None else argv)

    options = {
        "allow_system": "--allow-system-disk" in argv,
        "list_devices": "--list-devices" in argv,
    }

    positional = [a for a in argv if not a.startswith("--")]
    return positional, options


def print_device_table():
    """Print every attached device. Used by --list-devices."""
    devices = list_devices()
    if not devices:
        print("Could not enumerate devices on this platform.")
        return

    print()
    print("=" * 78)
    print("ATTACHED DEVICES")
    print("=" * 78)
    for dev in devices:
        prefix = "  "
        if dev["is_boot"]:
            prefix = "! "
        elif _looks_like_a_card(dev):
            prefix = "* "
        print(f"{prefix}{dev['id']:<12} {describe_device(dev)}")
    print()
    print("  * = looks like a removable camera card")
    print("  ! = the disk this computer booted from")
    print()


if __name__ == "__main__":
    print_device_table()
