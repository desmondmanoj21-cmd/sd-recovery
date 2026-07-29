#!/usr/bin/env python3
"""
exfat_recover.py — exFAT file recovery: photos and video (macOS/Linux)

Your SD card is exFAT (the standard format for SDXC cards over 32GB).
exFAT stores files in "directory entry sets" — small records holding the
filename, size, starting cluster, and a flag saying whether the file is
stored contiguously.

When a file is deleted, exFAT only clears the "in use" bit on those
records. The name, size, and starting cluster usually SURVIVE. That's what
lets us get files back with their real names.

This tool does two things:

  1. DIRECTORY WALK — follows the real directory tree from the root,
     including subfolders like DCIM, picking up both live and deleted
     entries still sitting in those folders.

  2. VOLUME SCAN — sweeps the whole card for "orphaned" entry sets whose
     parent folder record is gone. Every candidate is verified with the
     exFAT entry-set checksum, so false positives are near zero.

USAGE:
    sudo python3 exfat_recover.py ~/Downloads/exfat_recovered
        (no device named, so you get a list to pick from)

    sudo python3 exfat_recover.py /dev/rdisk6s1 ~/Downloads/exfat_recovered
        (device named directly; 6s1 or disk6s1 work too)

    python3 exfat_recover.py --list-devices
        (just show what's attached)

The 6 in these examples is only an example. Device numbers are handed out in
the order things are attached, so yours will be different and can change when
you reboot or replug the card. Run with no device, or --list-devices, to see
the real ones.

OPTIONS:
    --scan          Also sweep the whole volume for orphaned entries
                    (slow on a 128GB card, but finds the most)
    --all           Recover every file type, not just video/photo
    --deleted-only  Only recover files marked deleted
    --min-size=N    Skip files under N megabytes (default 0, i.e. keep
                    everything). Raise it to cut noise when hunting for
                    video; leave it alone when hunting for photographs,
                    which are usually well under a megabyte.
    --list          Show what was found WITHOUT extracting anything
    --carve         Ignore the filesystem entirely and hunt for raw file
                    data — both video and photographs
    --carve-video   Carve only video
    --carve-images  Carve only photographs
    --list-devices  Show attached devices and exit
    --allow-system-disk
                    Permit reading the disk this computer booted from

Read-only. This never writes to the SD card.
"""

import sys
import os
import struct
from datetime import datetime


# --- shared device selection ------------------------------------------------
# device_select.py is expected to sit alongside this script. If the scripts
# have been separated, fall back to requiring an explicit device path so this
# tool still runs on its own.
try:
    from device_select import (resolve_device, print_device_table,
                               add_device_arguments, DeviceError)
except ImportError:                                    # pragma: no cover
    class DeviceError(Exception):
        pass

    def add_device_arguments(argv=None):
        argv = list(sys.argv[1:] if argv is None else argv)
        return ([a for a in argv if not a.startswith("--")],
                {"allow_system": False, "list_devices": False})

    def print_device_table():
        print("device_select.py is not in this folder, so attached devices "
              "cannot be listed.\nKeep the scripts together, or name a device "
              "explicitly.")

    def resolve_device(argument=None, role="any", allow_system=False,
                       prefer_raw=True, quiet=False):
        if not argument:
            raise DeviceError(
                "No device given, and device_select.py is not in this folder "
                "to offer a list.\n"
                "Name one explicitly. Device numbers differ per machine and "
                "change between\nreboots, so check yours first:\n"
                "    diskutil list      (macOS)\n"
                "    lsblk              (Linux)")
        if not os.path.exists(argument):
            raise DeviceError(f"{argument} does not exist.")
        return argument

SECTOR = 512

ENTRY_FILE = 0x85          # File directory entry (in use)
ENTRY_FILE_DEL = 0x05      # ...same, deleted
ENTRY_STREAM = 0xC0        # Stream extension entry
ENTRY_STREAM_DEL = 0x40
ENTRY_NAME = 0xC1          # File name entry
ENTRY_NAME_DEL = 0x41

ATTR_DIRECTORY = 0x10
FLAG_NO_FAT_CHAIN = 0x02   # set => file is stored contiguously

MEDIA_EXTENSIONS = {
    ".mp4", ".mov", ".m4v", ".avi", ".mts", ".m2ts", ".mkv", ".wmv",
    ".mpg", ".mpeg", ".3gp", ".insv", ".insp", ".lrv", ".jpg", ".jpeg",
    ".png", ".heic", ".dng", ".raw", ".cr2", ".cr3", ".nef", ".arw",
    ".orf", ".rw2", ".gpr", ".wav", ".mp3",
}


class AlignedReader:
    """macOS raw devices require sector-aligned reads; this hides that."""

    def __init__(self, path):
        self.f = open(path, "rb")
        self.size = self._determine_size()

    def _determine_size(self):
        """
        Work out the device size.

        seek(0, SEEK_END) returns 0 on macOS raw character devices, so we
        fall back to the disk ioctls, and finally to probing by reading.
        """
        try:
            self.f.seek(0, os.SEEK_END)
            size = self.f.tell()
            self.f.seek(0)
            if size > 0:
                return size
        except OSError:
            pass

        # macOS disk ioctls
        try:
            import fcntl
            DKIOCGETBLOCKSIZE = 0x40046418
            DKIOCGETBLOCKCOUNT = 0x40086419
            bs = bytearray(4)
            bc = bytearray(8)
            fcntl.ioctl(self.f.fileno(), DKIOCGETBLOCKSIZE, bs)
            fcntl.ioctl(self.f.fileno(), DKIOCGETBLOCKCOUNT, bc)
            block_size = struct.unpack("<I", bytes(bs))[0]
            block_count = struct.unpack("<Q", bytes(bc))[0]
            if block_size and block_count:
                return block_size * block_count
        except Exception:
            pass

        return self._probe_size()

    def _readable(self, offset):
        """True if a sector can be read at this offset."""
        if offset < 0:
            return False
        try:
            self.f.seek(offset)
            return len(self.f.read(SECTOR)) == SECTOR
        except OSError:
            return False

    def _probe_size(self):
        """Binary-search for the end of the device by test reads."""
        if not self._readable(0):
            return 0

        lo = SECTOR
        hi = SECTOR
        limit = 1 << 46            # 64 TB ceiling
        while hi < limit and self._readable(hi - SECTOR):
            lo = hi
            hi *= 2

        while lo + SECTOR < hi:
            mid = ((lo + hi) // 2 // SECTOR) * SECTOR
            if mid <= lo:
                break
            if self._readable(mid - SECTOR):
                lo = mid
            else:
                hi = mid

        return lo

    def read_at(self, offset, length):
        if length <= 0 or offset < 0:
            return b""
        start = (offset // SECTOR) * SECTOR
        end = ((offset + length + SECTOR - 1) // SECTOR) * SECTOR
        try:
            self.f.seek(start)
            data = self.f.read(end - start)
        except OSError:
            return b""
        rel = offset - start
        return data[rel:rel + length]

    def close(self):
        self.f.close()


def entry_set_checksum(data):
    """
    exFAT entry-set checksum, computed over the whole entry set with the
    SetChecksum field itself (bytes 2-3) treated as zero.

    We restore the 'in use' bit (0x80) on each entry's type byte before
    checksumming, because deletion clears it — without restoring, a valid
    deleted set would fail its own checksum.
    """
    checksum = 0
    for i, b in enumerate(data):
        if i == 2 or i == 3:
            continue
        if i % 32 == 0:
            b = b | 0x80
        checksum = (((checksum << 15) | (checksum >> 1)) + b) & 0xFFFF
    return checksum


def decode_timestamp(value):
    """exFAT packs a timestamp into 32 bits."""
    if value == 0:
        return None
    try:
        second = (value & 0x1F) * 2
        minute = (value >> 5) & 0x3F
        hour = (value >> 11) & 0x1F
        day = (value >> 16) & 0x1F
        month = (value >> 21) & 0x0F
        year = ((value >> 25) & 0x7F) + 1980
        return datetime(year, month, day, hour, minute, min(second, 59))
    except ValueError:
        return None


class ExFATVolume:
    def __init__(self, path):
        self.reader = AlignedReader(path)
        boot = self.reader.read_at(0, 512)

        if boot[3:11] != b"EXFAT   ":
            # Try the backup VBR at sector 12
            backup = self.reader.read_at(12 * SECTOR, 512)
            if backup[3:11] == b"EXFAT   ":
                boot = backup
                print("Note: primary boot sector unreadable; "
                      "using backup at sector 12.\n")
            else:
                raise ValueError(self._diagnose(boot))

        self.bytes_per_sector = 1 << boot[0x6C]
        self.sectors_per_cluster = 1 << boot[0x6D]
        self.cluster_size = self.bytes_per_sector * self.sectors_per_cluster

        self.fat_offset = struct.unpack_from("<I", boot, 0x50)[0]
        self.fat_length = struct.unpack_from("<I", boot, 0x54)[0]
        self.heap_offset = struct.unpack_from("<I", boot, 0x58)[0]
        self.cluster_count = struct.unpack_from("<I", boot, 0x5C)[0]
        self.root_cluster = struct.unpack_from("<I", boot, 0x60)[0]
        self.volume_length = struct.unpack_from("<Q", boot, 0x48)[0]

        self.heap_byte_offset = self.heap_offset * self.bytes_per_sector
        self.fat_byte_offset = self.fat_offset * self.bytes_per_sector
        self.volume_bytes = self.volume_length * self.bytes_per_sector

    @staticmethod
    def _diagnose(boot):
        """
        Say what the volume actually IS, not just what it isn't.

        Reporting "not an exFAT volume" and stopping sends people off
        checking device names, when the real answer is usually that the drive
        is formatted with something this tool doesn't read.
        """
        oem = boot[3:11] if len(boot) >= 11 else b""
        signature = boot[0x1FE:0x200] if len(boot) >= 512 else b""

        found = None
        if oem == b"NTFS    ":
            found = "NTFS"
        elif len(boot) >= 512 and boot[0x52:0x57] == b"FAT32":
            found = "FAT32"
        elif len(boot) >= 512 and boot[0x36:0x3A] in (b"FAT1", b"FAT "):
            found = "FAT16 or FAT12"
        elif len(boot) >= 36 and boot[32:36] == b"NXSB":
            found = "APFS"
        elif oem[:3] == b"HFS":
            found = "HFS+"

        if found:
            message = (
                f"This volume is {found}, not exFAT, and this tool only reads "
                f"exFAT.\n"
                f"Nothing is wrong with the drive or the device name — the "
                f"format simply isn't one this tool handles.")
            if found.startswith("FAT"):
                message += (
                    "\n\nFAT32 and FAT16 are common on smaller USB sticks and "
                    "older cards.\nFor those, PhotoRec (part of TestDisk, free "
                    "and cross-platform) is the\ntool to reach for: it carves "
                    "by file signature and handles FAT well.")
            return message

        if signature == b"\x55\xAA":
            return (
                "No exFAT boot record here, though this does look like a boot "
                "sector.\nIf you named the whole disk, try the partition on it "
                "instead (disk4 -> disk4s1),\nor run with --list-devices to see "
                "both.")

        return (
            "No filesystem boot record found at all — this region looks blank "
            "or overwritten.\nIf you named the whole disk, try its partition "
            "instead, or --list-devices.\nfs_deepscan.py can also search the "
            "rest of the drive for a filesystem elsewhere.")

    def cluster_offset(self, cluster):
        return self.heap_byte_offset + (cluster - 2) * self.cluster_size
    def valid_cluster(self, cluster):
        return 2 <= cluster < self.cluster_count + 2

    def read_cluster(self, cluster):
        if not self.valid_cluster(cluster):
            return b""
        return self.reader.read_at(self.cluster_offset(cluster), self.cluster_size)

    def fat_next(self, cluster):
        offset = self.fat_byte_offset + cluster * 4
        raw = self.reader.read_at(offset, 4)
        if len(raw) < 4:
            return 0xFFFFFFFF
        return struct.unpack("<I", raw)[0]

    def cluster_chain(self, first, max_clusters):
        """Follow the FAT chain; returns (clusters, followed_chain_ok)."""
        clusters = []
        current = first
        seen = set()

        while len(clusters) < max_clusters:
            if not self.valid_cluster(current) or current in seen:
                return clusters, False
            seen.add(current)
            clusters.append(current)

            nxt = self.fat_next(current)
            if nxt in (0xFFFFFFFF, 0xFFFFFFF7):
                break
            if nxt == 0:
                # Chain was cleared — typical for deleted files
                return clusters, False
            current = nxt

        return clusters, True

    def contiguous_clusters(self, first, count):
        return list(range(first, first + count))

    def close(self):
        self.reader.close()


def parse_entry_set(data, offset, volume):
    """
    Parse a directory entry set starting at `offset`.
    Returns a dict describing the file, or None if it isn't valid.
    """
    if offset + 32 > len(data):
        return None

    type_byte = data[offset]
    if type_byte not in (ENTRY_FILE, ENTRY_FILE_DEL):
        return None

    deleted = (type_byte == ENTRY_FILE_DEL)
    secondary_count = data[offset + 1]

    if not (2 <= secondary_count <= 18):
        return None

    total_len = (secondary_count + 1) * 32
    if offset + total_len > len(data):
        return None

    entry_set = data[offset:offset + total_len]

    stored_checksum = struct.unpack_from("<H", entry_set, 2)[0]
    if entry_set_checksum(entry_set) != stored_checksum:
        return None

    attributes = struct.unpack_from("<H", entry_set, 4)[0]
    is_directory = bool(attributes & ATTR_DIRECTORY)
    modified = decode_timestamp(struct.unpack_from("<I", entry_set, 0x0C)[0])

    # --- Stream extension entry (must be the first secondary entry) ---
    stream = entry_set[32:64]
    if stream[0] not in (ENTRY_STREAM, ENTRY_STREAM_DEL):
        return None

    secondary_flags = stream[1]
    no_fat_chain = bool(secondary_flags & FLAG_NO_FAT_CHAIN)
    name_length = stream[3]
    first_cluster = struct.unpack_from("<I", stream, 0x14)[0]
    data_length = struct.unpack_from("<Q", stream, 0x18)[0]
    valid_length = struct.unpack_from("<Q", stream, 0x08)[0]

    if name_length == 0 or name_length > 255:
        return None
    if data_length > volume.volume_bytes:
        return None
    if data_length > 0 and not volume.valid_cluster(first_cluster):
        return None

    # --- File name entries ---
    name_chars = []
    for i in range(2, secondary_count + 1):
        entry = entry_set[i * 32:(i + 1) * 32]
        if entry[0] not in (ENTRY_NAME, ENTRY_NAME_DEL):
            break
        name_chars.append(entry[2:32])

    raw_name = b"".join(name_chars)[:name_length * 2]
    try:
        name = raw_name.decode("utf-16-le")
    except UnicodeDecodeError:
        return None

    name = "".join(c for c in name if c.isprintable())
    if not name:
        return None

    return {
        "name": name,
        "size": data_length,
        "valid_size": valid_length,
        "first_cluster": first_cluster,
        "contiguous": no_fat_chain,
        "deleted": deleted,
        "is_directory": is_directory,
        "modified": modified,
    }


def walk_directory(volume, cluster, path, results, visited, depth=0):
    """Recursively read a directory's clusters and collect entry sets."""
    if depth > 12 or cluster in visited:
        return
    visited.add(cluster)

    clusters, _ = volume.cluster_chain(cluster, 8192)

    for c in clusters:
        data = volume.read_cluster(c)
        if not data:
            continue

        offset = 0
        while offset + 32 <= len(data):
            type_byte = data[offset]

            if type_byte == 0x00:      # end of directory
                break

            info = parse_entry_set(data, offset, volume)
            if info:
                info["path"] = path
                if info["is_directory"]:
                    if not info["deleted"] and volume.valid_cluster(info["first_cluster"]):
                        walk_directory(volume, info["first_cluster"],
                                       f"{path}/{info['name']}", results,
                                       visited, depth + 1)
                else:
                    results.append(info)
                offset += 32 * (data[offset + 1] + 1)
            else:
                offset += 32


def scan_volume(volume, results):
    """Sweep the whole card for orphaned entry sets."""
    # Scan the ENTIRE device, not just the area the filesystem claims.
    # The exFAT header here covers only part of the partition, so stopping
    # at the declared volume length would skip a large region of the card.
    start = volume.heap_byte_offset
    # Scan as far as the device actually goes. Where the device size is
    # unknown, fall back to the length the filesystem claims.
    end = volume.reader.size or volume.volume_bytes

    print("\nVolume scan: sweeping for orphaned directory entries...")
    print(f"  Range: {start / (1024**3):.1f} GB to {end / (1024**3):.1f} GB")
    if volume.reader.size > volume.volume_bytes:
        extra = (volume.reader.size - volume.volume_bytes) / (1024 ** 3)
        print(f"  (including {extra:.1f} GB beyond what the filesystem claims)")
    print()

    chunk_size = 16 * 1024 * 1024
    offset = start
    found_before = len(results)

    while offset < end:
        data = volume.reader.read_at(offset, min(chunk_size, end - offset))
        if not data:
            break

        pos = 0
        while pos + 32 <= len(data):
            if data[pos] in (ENTRY_FILE, ENTRY_FILE_DEL):
                info = parse_entry_set(data, pos, volume)
                if info and not info["is_directory"]:
                    info["path"] = "(orphaned)"
                    results.append(info)
                    pos += 32 * (data[pos + 1] + 1)
                    continue
            pos += 32

        offset += len(data)
        done = (offset - start) / (1024 ** 3)
        total = (end - start) / (1024 ** 3)
        print(f"  {done:.1f} / {total:.1f} GB scanned — "
              f"{len(results) - found_before} orphaned entries found",
              end="\r", flush=True)

    print()


# --- Raw MP4 carving (independent of any filesystem structure) ---

KNOWN_TOP_BOXES = {
    b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot",
    b"uuid", b"moof", b"mfra", b"meta", b"pdin", b"sidx", b"styp", b"ssix",
}
KNOWN_BRANDS = {
    b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42",
    b"avc1", b"M4V ", b"M4A ", b"qt  ", b"3gp4", b"3gp5", b"3gp6",
    b"mmp4", b"dash", b"MSNV", b"NDAS", b"f4v ", b"XAVC",
}
MAX_CARVE_SIZE = 32 * 1024 * 1024 * 1024


def measure_mp4(reader, start, device_size):
    """Walk the MP4 box chain to find the true end of a file."""
    offset = start
    has_moov = False

    while offset < device_size:
        header = reader.read_at(offset, 16)
        if len(header) < 8:
            break

        size = int.from_bytes(header[0:4], "big")
        box_type = header[4:8]

        if box_type not in KNOWN_TOP_BOXES:
            break
        if size == 1:
            if len(header) < 16:
                break
            size = int.from_bytes(header[8:16], "big")
            if size < 16:
                break
        elif size == 0 or size < 8:
            break
        if size > MAX_CARVE_SIZE:
            break

        if box_type == b"moov":
            has_moov = True
        offset += size

    return offset - start, has_moov


def carve_mp4(volume, output_dir, min_size):
    """
    Scan the raw device for MP4 files, ignoring the filesystem entirely.

    This works anywhere on the card, including regions outside what the
    exFAT header covers, and doesn't care that the directory entries are gone.
    """
    reader = volume.reader
    device_size = reader.size or volume.volume_bytes

    print("\nRaw MP4 carve: scanning the whole card for video data...")
    print(f"  Range: 0 to {device_size / (1024**3):.1f} GB\n")

    chunk_size = 32 * 1024 * 1024
    offset = 0
    carry = b""
    carry_offset = 0
    candidates = []

    while offset < device_size:
        chunk = reader.read_at(offset, min(chunk_size, device_size - offset))
        if not chunk:
            break

        data = carry + chunk
        data_start = carry_offset if carry else offset

        pos = 0
        while True:
            idx = data.find(b"ftyp", pos)
            if idx == -1:
                break
            pos = idx + 1
            box_start = idx - 4
            if box_start < 0 or idx + 8 > len(data):
                continue
            size = int.from_bytes(data[box_start:box_start + 4], "big")
            brand = data[idx + 4:idx + 8]
            if 8 <= size <= 256 and brand in KNOWN_BRANDS:
                candidates.append(data_start + box_start)

        carry = data[-16:]
        carry_offset = offset + len(chunk) - 16
        offset += len(chunk)

        print(f"  {offset / (1024**3):.1f} / {device_size / (1024**3):.1f} GB — "
              f"{len(candidates)} candidate(s)", end="\r", flush=True)

    print(f"\n\n  Found {len(candidates)} MP4 signature(s). Measuring each...\n")

    if not candidates:
        print("  No MP4 signatures anywhere on the card.")
        return 0

    os.makedirs(output_dir, exist_ok=True)
    saved = 0
    skipped = 0

    for start in candidates:
        length, has_moov = measure_mp4(reader, start, device_size)
        if length < min_size or not has_moov:
            skipped += 1
            continue

        saved += 1
        out_path = os.path.join(output_dir, f"carved_{saved:03d}.mp4")
        written = 0
        with open(out_path, "wb") as out:
            remaining = length
            while remaining > 0:
                buf = reader.read_at(start + written, min(8 * 1024 * 1024, remaining))
                if not buf:
                    break
                out.write(buf)
                written += len(buf)
                remaining -= len(buf)

        print(f"  ✅ carved_{saved:03d}.mp4  ({written / (1024*1024):.1f} MB) "
              f"[has moov index]")

    print(f"\n  Carved {saved} file(s); skipped {skipped} without a usable index.")
    return saved


# --- Raw image carving (independent of any filesystem structure) -----------
#
# The MP4 carver above only finds video. If the directory entries are gone,
# a photograph has no other route home, so it needs the same treatment:
# find the signature, work out the true length by walking the file's own
# structure, and write out exactly that many bytes.
#
# Walking the structure matters. Cutting a fixed-size block around a
# signature gives files that are truncated or padded with the next photo,
# and JPEG in particular contains byte sequences that look like markers
# inside its compressed data, so the walk has to understand byte stuffing.

IMAGE_SCAN_WINDOW = 64 * 1024 * 1024      # most photos, including RAW, fit
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def measure_jpeg(data):
    """
    Length of the JPEG beginning at data[0], or None if it isn't one.

    Walks the segment structure rather than searching for the end marker,
    because FF D9 occurs by chance inside compressed image data. Inside
    entropy-coded data a real FF is stored as FF 00, so any other FF xx
    ends the scan properly.
    """
    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != 0xD8 or data[2] != 0xFF:
        return None

    pos = 2
    while pos < n - 1:
        if data[pos] != 0xFF:
            pos += 1
            continue

        marker = data[pos + 1]

        if marker == 0x00 or marker == 0xFF:      # stuffed byte or fill
            pos += 2
            continue
        if 0xD0 <= marker <= 0xD7:                # restart marker
            pos += 2
            continue
        if marker == 0xD9:                        # EOI: the file ends here
            return pos + 2
        if marker == 0xD8:                        # another SOI: malformed
            return None

        if pos + 4 > n:
            return None
        seg_len = int.from_bytes(data[pos + 2:pos + 4], "big")
        if seg_len < 2:
            return None

        if marker == 0xDA:                        # SOS: entropy data follows
            pos += 2 + seg_len
            while pos < n - 1:
                if data[pos] == 0xFF:
                    nxt = data[pos + 1]
                    if nxt == 0x00 or (0xD0 <= nxt <= 0xD7):
                        pos += 2
                        continue
                    break
                pos += 1
            continue

        pos += 2 + seg_len

    return None


def measure_png(data):
    """Length of the PNG at data[0] by walking its chunks to IEND."""
    if not data.startswith(PNG_MAGIC):
        return None

    pos = len(PNG_MAGIC)
    n = len(data)
    while pos + 8 <= n:
        length = int.from_bytes(data[pos:pos + 4], "big")
        ctype = data[pos + 4:pos + 8]
        if length > 0x7FFFFFFF:
            return None
        pos += 12 + length                        # len + type + data + CRC
        if ctype == b"IEND":
            return pos if pos <= n else None
        if not ctype.isalpha():
            return None
    return None


def carve_images(volume, output_dir, min_size):
    """
    Scan the raw device for photographs, ignoring the filesystem entirely.

    This is the photo equivalent of carve_mp4: it works even when every
    directory entry has been destroyed, which is the case where nothing
    else in this toolkit can help.
    """
    reader = volume.reader
    device_size = reader.size or volume.volume_bytes

    print("\nRaw image carve: scanning the whole drive for photographs...")
    print(f"  Range: 0 to {device_size / (1024**3):.1f} GB\n")

    chunk_size = 32 * 1024 * 1024
    offset = 0
    carry = b""
    carry_offset = 0
    candidates = []

    while offset < device_size:
        chunk = reader.read_at(offset, min(chunk_size, device_size - offset))
        if not chunk:
            break

        data = carry + chunk
        data_start = carry_offset if carry else offset

        for needle, kind in ((b"\xFF\xD8\xFF", "jpeg"), (PNG_MAGIC, "png")):
            pos = 0
            while True:
                idx = data.find(needle, pos)
                if idx == -1:
                    break
                pos = idx + 1
                candidates.append((data_start + idx, kind))

        carry = data[-16:]
        carry_offset = offset + len(chunk) - 16
        offset += len(chunk)

        print(f"  {offset / (1024**3):.1f} / {device_size / (1024**3):.1f} GB — "
              f"{len(candidates)} candidate(s)", end="\r", flush=True)

    candidates.sort()
    print(f"\n\n  Found {len(candidates)} image signature(s). Measuring each...\n")

    if not candidates:
        print("  No photographs found anywhere on the drive.")
        return 0

    os.makedirs(output_dir, exist_ok=True)
    saved = 0
    skipped = 0
    consumed_to = -1                 # end of the last image written out

    for start, kind in candidates:
        # A signature inside a file already carved is part of that file —
        # a thumbnail embedded in a photo's EXIF, most commonly.
        if start < consumed_to:
            continue

        window = reader.read_at(start, min(IMAGE_SCAN_WINDOW,
                                           device_size - start))
        if not window:
            continue

        length = measure_jpeg(window) if kind == "jpeg" else measure_png(window)
        if not length or length < min_size:
            skipped += 1
            continue

        saved += 1
        consumed_to = start + length
        ext = "jpg" if kind == "jpeg" else "png"
        out_path = os.path.join(output_dir, f"carved_{saved:04d}.{ext}")

        with open(out_path, "wb") as out:
            out.write(window[:length])

        print(f"  ✅ {os.path.basename(out_path)}  "
              f"({length / 1024:,.0f} KB)")

    print(f"\n  Carved {saved} image(s); skipped {skipped} "
          f"partial or unreadable signature(s).")
    return saved


def extract_file(volume, info, out_path):
    """Write a file's data out by resolving its clusters."""
    size = info["size"]
    if size == 0:
        open(out_path, "wb").close()
        return 0, "empty"

    cluster_count = (size + volume.cluster_size - 1) // volume.cluster_size
    method = ""

    if info["contiguous"]:
        clusters = volume.contiguous_clusters(info["first_cluster"], cluster_count)
        method = "contiguous"
    else:
        clusters, ok = volume.cluster_chain(info["first_cluster"], cluster_count)
        if ok and len(clusters) >= cluster_count:
            method = f"FAT chain ({len(clusters)} clusters)"
        else:
            clusters = volume.contiguous_clusters(info["first_cluster"], cluster_count)
            method = "assumed contiguous (chain cleared)"

    written = 0
    with open(out_path, "wb") as out:
        for c in clusters:
            if written >= size:
                break
            data = volume.read_cluster(c)
            if not data:
                break
            take = min(len(data), size - written)
            out.write(data[:take])
            written += take

    return written, method


def safe_name(name):
    cleaned = "".join(c for c in name if c.isprintable() and c not in '/\\:')
    return cleaned.strip() or "unnamed"


def summarize_findings(results):
    """Print a breakdown of what was found, so we can see what's on the card."""
    from collections import Counter

    if not results:
        return

    ext_counts = Counter()
    ext_bytes = Counter()
    samples = {}

    for info in results:
        ext = os.path.splitext(info["name"])[1].lower() or "(no extension)"
        ext_counts[ext] += 1
        ext_bytes[ext] += info["size"]
        samples.setdefault(ext, []).append(info)

    print("\n  What's actually on this card, by file type:")
    print(f"    {'EXT':<16} {'COUNT':>7} {'TOTAL SIZE':>12}  EXAMPLE")
    print("    " + "-" * 68)

    for ext, count in ext_counts.most_common(20):
        total_mb = ext_bytes[ext] / (1024 * 1024)
        ex = samples[ext][0]
        example = f"{ex['path']}/{ex['name']}"
        if len(example) > 34:
            example = "..." + example[-31:]
        size_str = f"{total_mb:,.1f} MB" if total_mb < 1024 else f"{total_mb/1024:,.1f} GB"
        print(f"    {ext:<16} {count:>7} {size_str:>12}  {example}")

    if len(ext_counts) > 20:
        print(f"    ... and {len(ext_counts) - 20} more file type(s)")

    biggest = sorted(results, key=lambda i: i["size"], reverse=True)[:8]
    print("\n  The 8 largest files found:")
    for info in biggest:
        size_mb = info["size"] / (1024 * 1024)
        status = "DELETED" if info["deleted"] else "active"
        mod = info["modified"].strftime("%Y-%m-%d") if info["modified"] else "unknown"
        print(f"    {size_mb:>9,.1f} MB  {status:<8} {mod}  "
              f"{info['path']}/{info['name']}")

    deleted_count = sum(1 for i in results if i["deleted"])
    print(f"\n  Totals: {len(results):,} file(s), "
          f"{deleted_count:,} marked deleted, "
          f"{sum(i['size'] for i in results) / (1024**3):,.1f} GB of data referenced")


def capacity_check(vol):
    """
    Compare the size exFAT thinks the volume is against the actual
    partition size. A large mismatch is a meaningful signal.
    """
    declared = vol.volume_bytes
    actual = vol.reader.size

    print(f"\n  Capacity cross-check:")
    print(f"    exFAT header says volume is: {declared / (1024**3):,.1f} GiB")

    if actual == 0:
        print("    Actual device size:          could not be determined")
        return

    print(f"    Actual device size is:       {actual / (1024**3):,.1f} GiB")

    ratio = declared / actual
    if ratio < 0.9:
        print(f"    ⚠️  The filesystem only covers {ratio*100:.0f}% of the partition.")
        print("    This can mean: the card was formatted at a smaller size before,")
        print("    OR the card reports a larger capacity than it physically has")
        print("    (common with counterfeit cards, and a classic cause of files")
        print("    corrupting once writes pass the real capacity).")
    elif ratio > 1.05:
        print("    ⚠️  The filesystem claims MORE space than the partition has.")
        print("    The boot sector may be stale or from a previous format.")
    else:
        print("    ✅ These agree — the filesystem geometry looks consistent.")


def looks_like_device_token(token):
    """
    True if this positional argument names a device rather than a folder.

    This tool takes both a device and an output folder, and the device is now
    optional, so the two have to be told apart rather than assuming the first
    one is the device. Something is a device if it is:

      - under /dev/                       e.g. /dev/rdisk6s1
      - a bare identifier                 e.g. disk6s1, 6s1, 6
      - an existing thing that is not a directory, which covers device nodes
        in unusual places and disk image files (useful for testing against a
        dd image rather than the card itself)

    Everything else is the output folder, which typically does not exist yet.
    """
    import re
    if token.startswith("/dev/"):
        return True
    if re.fullmatch(r"(r?disk)?\d+(s\d+)?", token):
        return True
    expanded = os.path.expanduser(token)
    return os.path.exists(expanded) and not os.path.isdir(expanded)


def main():
    args, options = add_device_arguments()
    flags = {a for a in sys.argv[1:] if a.startswith("--")}

    if options["list_devices"]:
        print_device_table()
        return

    if "--help" in flags or "-h" in sys.argv:
        print(__doc__)
        return

    device_token = None
    output_dir = None
    for arg in args:
        if device_token is None and looks_like_device_token(arg):
            device_token = arg
        elif output_dir is None:
            output_dir = os.path.expanduser(arg)

    carve_video_only = "--carve-video" in flags
    carve_images_only = "--carve-images" in flags
    do_scan = "--scan" in flags
    do_carve = ("--carve" in flags or carve_video_only or carve_images_only)
    media_only = "--all" not in flags
    deleted_only = "--deleted-only" in flags
    list_only = "--list" in flags

    if not list_only and not output_dir:
        print("Error: you must give an output folder (or use --list).")
        sys.exit(1)

    min_size_mb = 0.0
    for f in flags:
        if f.startswith("--min-size"):
            try:
                min_size_mb = float(f.split("=", 1)[1])
            except (IndexError, ValueError):
                pass
    min_size = int(min_size_mb * 1024 * 1024)

    try:
        device_path = resolve_device(device_token, role="partition",
                                     allow_system=options["allow_system"])
    except DeviceError as e:
        print(f"Error: {e}")
        sys.exit(1)

    try:
        vol = ExFATVolume(device_path)
    except (ValueError, OSError) as e:
        print(f"Error: {e}")
        sys.exit(1)

    print("=" * 62)
    print(f"exFAT volume: {device_path}")
    print(f"  Cluster size:  {vol.cluster_size:,} bytes")
    print(f"  Cluster count: {vol.cluster_count:,}")
    print(f"  Root cluster:  {vol.root_cluster}")
    print(f"  Volume size:   {vol.volume_bytes / (1024**3):.1f} GB")
    print("=" * 62)

    results = []

    print("\nPass 1: walking the directory tree...")
    walk_directory(vol, vol.root_cluster, "", results, set())
    print(f"  Found {len(results)} file entr(ies) in the directory tree.")

    capacity_check(vol)
    summarize_findings(results)

    if do_scan:
        scan_volume(vol, results)

    # Deduplicate on (name, first cluster, size). The directory walk runs
    # first, so a real path is already stored by the time the volume scan
    # offers the same file as "(orphaned)" — and a real path is the better
    # record, so only an existing orphan gets replaced.
    unique = {}
    for info in results:
        key = (info["name"], info["first_cluster"], info["size"])
        if key not in unique or unique[key]["path"] == "(orphaned)":
            unique[key] = info
    results = list(unique.values())

    # Apply filters
    filtered = []
    for info in results:
        if deleted_only and not info["deleted"]:
            continue
        if info["size"] < min_size:
            continue
        ext = os.path.splitext(info["name"])[1].lower()
        if media_only and ext not in MEDIA_EXTENSIONS:
            continue
        filtered.append(info)

    filtered.sort(key=lambda i: i["size"], reverse=True)

    print(f"\n{len(filtered)} file(s) match your filters.\n")

    if do_carve:
        if not output_dir:
            print("Error: --carve needs an output folder.")
            vol.close()
            return
        carve_root = os.path.join(output_dir, "carved")
        if not carve_images_only:
            carve_mp4(vol, carve_root, min_size)
        if not carve_video_only:
            carve_images(vol, carve_root, max(min_size, 4096))

    if not filtered:
        print("No directory entries matched. Things to try:")
        print("  --all           include non-media file types")
        print("  --min-size=0    include small files")
        print("  --scan          sweep the whole card for orphaned entries")
        print("  --carve         ignore the filesystem and hunt for raw video and photos")
        vol.close()
        return

    print(f"{'STATUS':<9} {'SIZE':>10}  {'MODIFIED':<17} {'LAYOUT':<12} NAME")
    print("-" * 78)
    for info in filtered:
        status = "DELETED" if info["deleted"] else "active"
        size_mb = info["size"] / (1024 * 1024)
        mod = info["modified"].strftime("%Y-%m-%d %H:%M") if info["modified"] else "unknown"
        layout = "contiguous" if info["contiguous"] else "FAT chain"
        print(f"{status:<9} {size_mb:>9.1f}M  {mod:<17} {layout:<12} "
              f"{info['path']}/{info['name']}")

    if list_only:
        print("\n(--list mode: nothing was extracted)")
        vol.close()
        return

    os.makedirs(output_dir, exist_ok=True)
    print(f"\nPass 2: extracting to {output_dir}\n")

    seen = {}
    recovered = 0

    for info in filtered:
        base = safe_name(info["name"])
        counter = seen.get(base, 0)
        out_name = base
        if counter:
            stem, ext = os.path.splitext(base)
            out_name = f"{stem}_{counter}{ext}"
        seen[base] = counter + 1

        out_path = os.path.join(output_dir, out_name)

        try:
            written, method = extract_file(vol, info, out_path)
        except OSError as e:
            print(f"  ⚠️  {out_name}: {e}")
            continue

        pct = (written / info["size"] * 100) if info["size"] else 100
        mark = "✅" if pct > 99 else "⚠️ "
        print(f"  {mark} {out_name}  ({written / (1024*1024):.1f} MB, "
              f"{pct:.0f}%, {method})")
        recovered += 1

    print("\n" + "=" * 62)
    print(f"Recovered {recovered} file(s) to: {output_dir}")

    extensions = {os.path.splitext(i["name"])[1].lower() for i in filtered}
    if extensions & {".mp4", ".mov", ".m4v", ".avi", ".mts", ".m2ts", ".lrv"}:
        print("For the video, try VLC first — it is far more tolerant of")
        print("damaged files than QuickTime.")
    if extensions & {".jpg", ".jpeg", ".png", ".heic", ".dng", ".cr2",
                     ".cr3", ".nef", ".arw", ".orf", ".rw2", ".gpr"}:
        print("For the photographs, open them normally. Anything that will not")
        print("open is worth a look with inspect_media.py, which reports what")
        print("the file really is.")
    print("=" * 62)

    vol.close()


if __name__ == "__main__":
    main()
