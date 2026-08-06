#!/usr/bin/env python3
"""
fs_identify.py — Identify what filesystem is actually on a volume.

Partition type bytes lie: MBR type 0x07 is used for BOTH NTFS and exFAT,
so `diskutil list` showing "Windows_NTFS" doesn't prove much. This reads
the actual boot sector and reports what's really there, plus checks
backup boot sectors in case the primary one is damaged.

USAGE:
    sudo python3 fs_identify.py /dev/rdisk6s1

Read-only. Never writes to the device.
"""

import sys
import os
import struct

SECTOR = 512


def read_at(f, offset, length):
    """Sector-aligned read (required for macOS raw devices)."""
    start = (offset // SECTOR) * SECTOR
    end = ((offset + length + SECTOR - 1) // SECTOR) * SECTOR
    f.seek(start)
    data = f.read(end - start)
    rel = offset - start
    return data[rel:rel + length]


def hexdump(data, base=0, length=96):
    lines = []
    for i in range(0, min(len(data), length), 16):
        chunk = data[i:i + 16]
        hexpart = " ".join(f"{b:02x}" for b in chunk).ljust(47)
        asciipart = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"  {base + i:08x}  {hexpart}  |{asciipart}|")
    return "\n".join(lines)


def identify(boot):
    """Return (name, details) for a boot sector."""
    if len(boot) < 512:
        return "UNREADABLE", {}

    oem = boot[3:11]

    if oem == b"NTFS    ":
        bps = struct.unpack_from("<H", boot, 0x0B)[0]
        spc = boot[0x0D]
        if spc > 0x80:
            spc = 1 << (256 - spc)
        return "NTFS", {
            "bytes/sector": bps,
            "sectors/cluster": spc,
            "cluster size": bps * spc,
            "total sectors": struct.unpack_from("<Q", boot, 0x28)[0],
            "MFT cluster": struct.unpack_from("<Q", boot, 0x30)[0],
        }

    if oem == b"EXFAT   ":
        return "exFAT", {
            "partition offset (sectors)": struct.unpack_from("<Q", boot, 0x40)[0],
            "volume length (sectors)": struct.unpack_from("<Q", boot, 0x48)[0],
            "FAT offset (sectors)": struct.unpack_from("<I", boot, 0x50)[0],
            "FAT length (sectors)": struct.unpack_from("<I", boot, 0x54)[0],
            "cluster heap offset": struct.unpack_from("<I", boot, 0x58)[0],
            "cluster count": struct.unpack_from("<I", boot, 0x5C)[0],
            "root dir cluster": struct.unpack_from("<I", boot, 0x60)[0],
            "bytes/sector": 1 << boot[0x6C],
            "sectors/cluster": 1 << boot[0x6D],
            "cluster size": (1 << boot[0x6C]) * (1 << boot[0x6D]),
            "number of FATs": boot[0x6E],
        }

    # FAT12/16/32
    if boot[0x1FE:0x200] == b"\x55\xAA":
        fs_type_32 = boot[0x52:0x5A]
        fs_type_16 = boot[0x36:0x3E]
        if fs_type_32.startswith(b"FAT32"):
            return "FAT32", {
                "OEM": oem.decode("ascii", "replace"),
                "bytes/sector": struct.unpack_from("<H", boot, 0x0B)[0],
                "sectors/cluster": boot[0x0D],
            }
        if fs_type_16.startswith(b"FAT"):
            return "FAT16/12", {
                "OEM": oem.decode("ascii", "replace"),
                "bytes/sector": struct.unpack_from("<H", boot, 0x0B)[0],
                "sectors/cluster": boot[0x0D],
            }

    return "UNKNOWN", {"OEM field": repr(oem)}


def scan_for_structures(f, device_size):
    """Look for filesystem structures in case the boot sector is wiped."""
    print("\nScanning first 64 MB for filesystem structures...")

    found = {
        "NTFS MFT records (FILE)": 0,
        "exFAT boot signature (EXFAT)": 0,
        "NTFS boot signature": 0,
        "MP4 ftyp signatures": 0,
    }
    first_hits = {}

    limit = min(64 * 1024 * 1024, device_size)
    chunk_size = 8 * 1024 * 1024
    offset = 0

    while offset < limit:
        data = read_at(f, offset, min(chunk_size, limit - offset))
        if not data:
            break

        for label, needle in (
            ("NTFS MFT records (FILE)", b"FILE\x30\x00\x03\x00"),
            ("exFAT boot signature (EXFAT)", b"EXFAT   "),
            ("NTFS boot signature", b"NTFS    "),
            ("MP4 ftyp signatures", b"ftyp"),
        ):
            pos = 0
            while True:
                idx = data.find(needle, pos)
                if idx == -1:
                    break
                found[label] += 1
                if label not in first_hits:
                    first_hits[label] = offset + idx
                pos = idx + 1

        offset += len(data)
        print(f"  ...{offset / (1024*1024):.0f} MB scanned", end="\r", flush=True)

    print(" " * 40, end="\r")
    for label, count in found.items():
        loc = first_hits.get(label)
        loc_str = f", first at byte {loc:,}" if loc is not None else ""
        print(f"  {label}: {count}{loc_str}")

    return found, first_hits


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(1)

    path = sys.argv[1]
    if not os.path.exists(path):
        print(f"Error: {path} does not exist.")
        sys.exit(1)

    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        device_size = f.tell()
        f.seek(0)

        print("=" * 62)
        print(f"Device:      {path}")
        print(f"Size:        {device_size / (1024**3):.2f} GB ({device_size:,} bytes)")
        print("=" * 62)

        # --- Primary boot sector ---
        boot = read_at(f, 0, 512)
        name, details = identify(boot)

        print(f"\nPRIMARY BOOT SECTOR (offset 0): {name}")
        for k, v in details.items():
            print(f"    {k}: {v}")
        print("\n  First 96 bytes:")
        print(hexdump(boot, 0))

        # --- exFAT backup VBR lives at sector 12 ---
        backup12 = read_at(f, 12 * SECTOR, 512)
        name12, details12 = identify(backup12)
        print(f"\nBACKUP VBR (sector 12, where exFAT keeps its backup): {name12}")
        for k, v in details12.items():
            print(f"    {k}: {v}")

        # --- NTFS backup boot sector lives at the last sector ---
        if device_size > SECTOR:
            last = read_at(f, device_size - SECTOR, 512)
            name_last, details_last = identify(last)
            print(f"\nLAST SECTOR (where NTFS keeps its backup): {name_last}")
            for k, v in details_last.items():
                print(f"    {k}: {v}")

        # --- Fallback scan ---
        scan_for_structures(f, device_size)

        print("\n" + "=" * 62)
        print("VERDICT")
        print("=" * 62)

        candidates = [n for n in (name, name12, locals().get("name_last"))
                      if n and n not in ("UNKNOWN", "UNREADABLE")]
        if candidates:
            print(f"  Filesystem appears to be: {candidates[0]}")
            if name in ("UNKNOWN", "UNREADABLE") and candidates:
                print("  ⚠️  The PRIMARY boot sector is damaged, but a backup survives.")
                print("     That alone could explain why your files stopped working.")
        else:
            print("  No valid boot sector found in any location.")
            print("  The filesystem headers are likely wiped or overwritten.")

        print("\nSend this whole output back and I'll build the matching recovery tool.")


if __name__ == "__main__":
    main()
