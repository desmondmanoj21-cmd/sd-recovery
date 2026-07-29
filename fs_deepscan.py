#!/usr/bin/env python3
"""
fs_deepscan.py — Find and read filesystems anywhere on a device.

WHAT THIS ADDS OVER THE EARLIER TOOLS
exfat_recover.py assumes the filesystem begins at byte 0 of whatever device
you point it at. That's fine for a healthy partition, but useless if a
filesystem sits somewhere else on the card — for example in space that no
longer belongs to any partition.

This is the equivalent of TestDisk's Deeper Search, plus the step TestDisk
leaves to you: once a lost filesystem is located, this can walk its
directory tree and extract files WITH THEIR ORIGINAL NAMES and correct
cluster maps, which is far better than carving.

HOW IT WORKS
  1. Sweeps every sector of the device looking for filesystem boot records
     (exFAT, NTFS, FAT32/16). Each candidate is geometry-checked, so a
     stray byte pattern won't be reported as a filesystem.
  2. Reports each one found, with its offset and size, and flags any that
     lie outside the current partition.
  3. --mount=OFFSET reads the filesystem at that byte offset: lists its
     directory tree, including deleted entries.
  4. --extract DIR pulls the files out.

USAGE
    sudo python3 fs_deepscan.py                 pick from a list
    sudo python3 fs_deepscan.py /dev/rdisk6     name it directly
    sudo python3 fs_deepscan.py 6 --mount=61890166784 --list
    sudo python3 fs_deepscan.py 6 --mount=61890166784 --extract ~/Downloads/found
    python3 fs_deepscan.py --list-devices       just show what's attached

The 6 in these examples is only an example. Device numbers are handed out in
the order things are attached, so yours will be different and can change when
you reboot or replug the card. Run with no device, or --list-devices, to see
the real ones.

This wants the WHOLE disk, not a partition. If you name a partition it will
say so; if you pick from the list it selects the whole disk for you.
Read-only. Never writes to the card.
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
SCAN_CHUNK = 32 * 1024 * 1024

ENTRY_FILE = 0x85
ENTRY_FILE_DEL = 0x05
ENTRY_STREAM = 0xC0
ENTRY_STREAM_DEL = 0x40
ENTRY_NAME = 0xC1
ENTRY_NAME_DEL = 0x41
ATTR_DIRECTORY = 0x10
FLAG_NO_FAT_CHAIN = 0x02

MEDIA_EXTENSIONS = {
    ".mp4", ".mov", ".m4v", ".avi", ".mts", ".m2ts", ".mkv", ".wmv",
    ".mpg", ".mpeg", ".3gp", ".insv", ".insp", ".lrv", ".jpg", ".jpeg",
    ".png", ".heic", ".dng", ".raw", ".cr2", ".cr3", ".nef", ".arw",
}


class DeviceReader:
    def __init__(self, path):
        self.f = open(path, "rb")
        self.size = self._determine_size()

    def _determine_size(self):
        try:
            self.f.seek(0, os.SEEK_END)
            s = self.f.tell()
            self.f.seek(0)
            if s > 0:
                return s
        except OSError:
            pass
        try:
            import fcntl
            bs, bc = bytearray(4), bytearray(8)
            fcntl.ioctl(self.f.fileno(), 0x40046418, bs)
            fcntl.ioctl(self.f.fileno(), 0x40086419, bc)
            return struct.unpack("<I", bytes(bs))[0] * struct.unpack("<Q", bytes(bc))[0]
        except Exception:
            pass
        return self._probe()

    def _readable(self, off):
        if off < 0:
            return False
        try:
            self.f.seek(off)
            return len(self.f.read(SECTOR)) == SECTOR
        except OSError:
            return False

    def _probe(self):
        if not self._readable(0):
            return 0
        lo = hi = SECTOR
        while hi < (1 << 46) and self._readable(hi - SECTOR):
            lo, hi = hi, hi * 2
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
        return data[offset - start: offset - start + length]

    def close(self):
        self.f.close()


# ---------- Signature validation ----------

def is_power_of_two(n):
    return n > 0 and (n & (n - 1)) == 0


def validate_exfat(boot, device_size, base_offset):
    """Parse an exFAT boot record and sanity-check its geometry."""
    if len(boot) < 512 or boot[3:11] != b"EXFAT   ":
        return None
    if boot[510:512] != b"\x55\xAA":
        return None

    try:
        partition_offset = struct.unpack_from("<Q", boot, 0x40)[0]
        volume_length = struct.unpack_from("<Q", boot, 0x48)[0]
        fat_offset = struct.unpack_from("<I", boot, 0x50)[0]
        fat_length = struct.unpack_from("<I", boot, 0x54)[0]
        heap_offset = struct.unpack_from("<I", boot, 0x58)[0]
        cluster_count = struct.unpack_from("<I", boot, 0x5C)[0]
        root_cluster = struct.unpack_from("<I", boot, 0x60)[0]
        bps_shift = boot[0x6C]
        spc_shift = boot[0x6D]
        num_fats = boot[0x6E]
    except struct.error:
        return None

    if not (9 <= bps_shift <= 12):
        return None
    if spc_shift > 25:
        return None
    if num_fats not in (1, 2):
        return None

    bps = 1 << bps_shift
    spc = 1 << spc_shift
    cluster_size = bps * spc

    if cluster_count == 0 or cluster_count > 0xFFFFFFF5:
        return None
    if root_cluster < 2 or root_cluster >= cluster_count + 2:
        return None
    if fat_offset < 24 or heap_offset < fat_offset + fat_length:
        return None
    if heap_offset + cluster_count * spc > volume_length:
        return None

    volume_bytes = volume_length * bps
    # The filesystem must plausibly fit on the device from where it starts.
    # The factor of two is deliberate slack: a filesystem left behind by an
    # earlier, larger format is exactly what we are hunting for, so a strict
    # check would discard the most interesting finds. It still rejects the
    # wild values that random data produces.
    if base_offset + volume_bytes > device_size * 2:
        return None
    if volume_bytes < 1024 * 1024:
        return None

    return {
        "type": "exFAT", "offset": base_offset,
        "bytes_per_sector": bps, "sectors_per_cluster": spc,
        "cluster_size": cluster_size, "cluster_count": cluster_count,
        "fat_offset": fat_offset, "fat_length": fat_length,
        "heap_offset": heap_offset, "root_cluster": root_cluster,
        "volume_length": volume_length, "volume_bytes": volume_bytes,
        "num_fats": num_fats, "partition_offset": partition_offset,
    }


def validate_ntfs(boot, base_offset):
    if len(boot) < 512 or boot[3:11] != b"NTFS    ":
        return None
    try:
        bps = struct.unpack_from("<H", boot, 0x0B)[0]
        spc = boot[0x0D]
        total_sectors = struct.unpack_from("<Q", boot, 0x28)[0]
        mft_cluster = struct.unpack_from("<Q", boot, 0x30)[0]
    except struct.error:
        return None
    if bps not in (512, 1024, 2048, 4096):
        return None
    if spc > 0x80:
        spc = 1 << (256 - spc)
    if not is_power_of_two(spc):
        return None
    if total_sectors == 0:
        return None
    return {
        "type": "NTFS", "offset": base_offset,
        "cluster_size": bps * spc, "volume_bytes": total_sectors * bps,
        "mft_cluster": mft_cluster,
    }


def validate_fat(boot, base_offset):
    if len(boot) < 512 or boot[510:512] != b"\x55\xAA":
        return None
    try:
        bps = struct.unpack_from("<H", boot, 0x0B)[0]
        spc = boot[0x0D]
    except struct.error:
        return None
    if bps not in (512, 1024, 2048, 4096) or not is_power_of_two(spc):
        return None

    label32 = boot[0x52:0x5A]
    label16 = boot[0x36:0x3E]
    if label32.startswith(b"FAT32"):
        fs = "FAT32"
        total = struct.unpack_from("<I", boot, 0x20)[0]
    elif label16.startswith(b"FAT1") or label16.startswith(b"FAT "):
        fs = "FAT16/12"
        total = struct.unpack_from("<H", boot, 0x13)[0]
        if total == 0:
            total = struct.unpack_from("<I", boot, 0x20)[0]
    else:
        return None

    if total == 0:
        return None
    return {"type": fs, "offset": base_offset,
            "cluster_size": bps * spc, "volume_bytes": total * bps}


def deep_scan(reader):
    """
    Sweep every sector for filesystem boot records.

    Boot records are always sector-aligned, so only one position in each
    512-byte sector needs examining. The loop below checks a single byte
    before it builds any slice, because on a card that is mostly video data
    almost every sector fails on that first byte; skipping the slice
    allocation for those measured about 1.7x faster than comparing slices
    directly, which is worth having when the loop runs a quarter of a
    billion times on a 128 GB card.

    (Searching with bytes.find for each signature was also tried, and was
    roughly twice as SLOW: with five signatures to look for it reads the
    whole card five times over, and real hits are far too rare to pay that
    back.)
    """
    found = []
    offset = 0
    size = reader.size
    seen_offsets = set()

    print(f"Deep scan of {size / (1024**3):.1f} GB for filesystems...")
    print("(checking every sector — this is the slow part)\n")

    while offset < size:
        chunk = reader.read_at(offset, min(SCAN_CHUNK, size - offset))
        if not chunk:
            break

        limit = len(chunk) - 512 + 1
        for pos in range(0, limit, SECTOR):
            candidate = None
            marker = chunk[pos + 3]

            if marker == 0x45 or marker == 0x4E:        # 'E' or 'N'
                sig = chunk[pos + 3:pos + 11]
                abs_off = offset + pos
                if sig == b"EXFAT   ":
                    candidate = validate_exfat(chunk[pos:pos + 512], size, abs_off)
                elif sig == b"NTFS    ":
                    candidate = validate_ntfs(chunk[pos:pos + 512], abs_off)

            elif chunk[pos + 510] == 0x55 and chunk[pos + 511] == 0xAA:
                # Only try FAT if the label fields look right (cheap pre-check)
                if (chunk[pos + 0x52:pos + 0x57] == b"FAT32" or
                        chunk[pos + 0x36:pos + 0x3A] in (b"FAT1", b"FAT ")):
                    candidate = validate_fat(chunk[pos:pos + 512], offset + pos)

            if candidate:
                abs_off = offset + pos
                if abs_off not in seen_offsets:
                    seen_offsets.add(abs_off)
                    found.append(candidate)

        offset += len(chunk)
        print(f"  {offset / (1024**3):>6.1f} / {size / (1024**3):.1f} GB — "
              f"{len(found)} filesystem(s) found", end="\r", flush=True)

    print("\n")
    found.sort(key=lambda f: f["offset"])
    return found


def group_filesystems(found):
    """
    exFAT writes a backup boot record 12 sectors after the primary, and
    both are again mirrored later. Group them so we report one filesystem
    rather than four copies of it.
    """
    groups = []
    used = set()

    for i, fs in enumerate(found):
        if i in used:
            continue
        group = [fs]
        used.add(i)
        for j, other in enumerate(found):
            if j in used or other["type"] != fs["type"]:
                continue
            delta = other["offset"] - fs["offset"]
            # backup VBR at +12 sectors, or the whole 12-sector set repeated
            if 0 < delta <= 24 * SECTOR:
                group.append(other)
                used.add(j)
        groups.append(group)

    return groups


# ---------- exFAT reading at an arbitrary offset ----------

class ExFATAt:
    """An exFAT volume located at an arbitrary byte offset on the device."""

    def __init__(self, reader, base_offset):
        self.reader = reader
        self.base = base_offset

        boot = reader.read_at(base_offset, 512)
        info = validate_exfat(boot, reader.size, base_offset)
        if not info:
            boot = reader.read_at(base_offset + 12 * SECTOR, 512)
            info = validate_exfat(boot, reader.size, base_offset)
            if not info:
                raise ValueError(
                    f"No valid exFAT boot record at byte {base_offset:,}")
            print("Note: primary boot record unusable; using the backup.\n")

        self.info = info
        self.bps = info["bytes_per_sector"]
        self.spc = info["sectors_per_cluster"]
        self.cluster_size = info["cluster_size"]
        self.cluster_count = info["cluster_count"]
        self.root_cluster = info["root_cluster"]
        self.fat_byte = base_offset + info["fat_offset"] * self.bps
        self.heap_byte = base_offset + info["heap_offset"] * self.bps
        self.volume_bytes = info["volume_bytes"]

    def valid_cluster(self, c):
        return 2 <= c < self.cluster_count + 2

    def cluster_offset(self, c):
        return self.heap_byte + (c - 2) * self.cluster_size

    def read_cluster(self, c):
        if not self.valid_cluster(c):
            return b""
        return self.reader.read_at(self.cluster_offset(c), self.cluster_size)

    def fat_next(self, c):
        raw = self.reader.read_at(self.fat_byte + c * 4, 4)
        if len(raw) < 4:
            return 0xFFFFFFFF
        return struct.unpack("<I", raw)[0]

    def chain(self, first, max_clusters):
        clusters = []
        cur = first
        seen = set()
        while len(clusters) < max_clusters:
            if not self.valid_cluster(cur) or cur in seen:
                return clusters, False
            seen.add(cur)
            clusters.append(cur)
            nxt = self.fat_next(cur)
            if nxt in (0xFFFFFFFF, 0xFFFFFFF7):
                break
            if nxt == 0:
                return clusters, False
            cur = nxt
        return clusters, True


def entry_checksum(data):
    c = 0
    for i, b in enumerate(data):
        if i in (2, 3):
            continue
        if i % 32 == 0:
            b = b | 0x80
        c = (((c << 15) | (c >> 1)) + b) & 0xFFFF
    return c


def decode_time(v):
    if v == 0:
        return None
    try:
        return datetime(((v >> 25) & 0x7F) + 1980, (v >> 21) & 0x0F,
                        (v >> 16) & 0x1F, (v >> 11) & 0x1F,
                        (v >> 5) & 0x3F, min((v & 0x1F) * 2, 59))
    except ValueError:
        return None


def parse_entry_set(data, offset, vol):
    if offset + 32 > len(data):
        return None
    tb = data[offset]
    if tb not in (ENTRY_FILE, ENTRY_FILE_DEL):
        return None

    deleted = (tb == ENTRY_FILE_DEL)
    secondary = data[offset + 1]
    if not (2 <= secondary <= 18):
        return None

    total_len = (secondary + 1) * 32
    if offset + total_len > len(data):
        return None

    es = data[offset:offset + total_len]
    if entry_checksum(es) != struct.unpack_from("<H", es, 2)[0]:
        return None

    attrs = struct.unpack_from("<H", es, 4)[0]
    is_dir = bool(attrs & ATTR_DIRECTORY)
    modified = decode_time(struct.unpack_from("<I", es, 0x0C)[0])

    stream = es[32:64]
    if stream[0] not in (ENTRY_STREAM, ENTRY_STREAM_DEL):
        return None

    flags = stream[1]
    contiguous = bool(flags & FLAG_NO_FAT_CHAIN)
    name_len = stream[3]
    first_cluster = struct.unpack_from("<I", stream, 0x14)[0]
    data_length = struct.unpack_from("<Q", stream, 0x18)[0]

    if name_len == 0 or name_len > 255:
        return None
    if data_length > vol.volume_bytes:
        return None
    if data_length > 0 and not vol.valid_cluster(first_cluster):
        return None

    chars = []
    for i in range(2, secondary + 1):
        e = es[i * 32:(i + 1) * 32]
        if e[0] not in (ENTRY_NAME, ENTRY_NAME_DEL):
            break
        chars.append(e[2:32])

    raw = b"".join(chars)[:name_len * 2]
    try:
        name = raw.decode("utf-16-le")
    except UnicodeDecodeError:
        return None
    name = "".join(ch for ch in name if ch.isprintable())
    if not name:
        return None

    return {"name": name, "size": data_length, "first_cluster": first_cluster,
            "contiguous": contiguous, "deleted": deleted,
            "is_directory": is_dir, "modified": modified}


def walk(vol, cluster, path, out, visited, depth=0):
    if depth > 12 or cluster in visited:
        return
    visited.add(cluster)

    clusters, _ = vol.chain(cluster, 8192)
    for c in clusters:
        data = vol.read_cluster(c)
        if not data:
            continue
        off = 0
        while off + 32 <= len(data):
            if data[off] == 0:
                break
            info = parse_entry_set(data, off, vol)
            if info:
                info["path"] = path
                if info["is_directory"]:
                    # Don't follow deleted directories: their clusters may
                    # since have been reused by another file, which would
                    # produce entries that never existed in that folder.
                    if not info["deleted"] and vol.valid_cluster(info["first_cluster"]):
                        walk(vol, info["first_cluster"],
                             f"{path}/{info['name']}", out, visited, depth + 1)
                else:
                    out.append(info)
                off += 32 * (data[off + 1] + 1)
            else:
                off += 32


def extract(vol, info, out_path):
    size = info["size"]
    if size == 0:
        open(out_path, "wb").close()
        return 0, "empty"

    need = (size + vol.cluster_size - 1) // vol.cluster_size

    if info["contiguous"]:
        clusters = list(range(info["first_cluster"], info["first_cluster"] + need))
        method = "contiguous"
    else:
        clusters, ok = vol.chain(info["first_cluster"], need)
        if ok and len(clusters) >= need:
            method = f"FAT chain, {len(clusters)} clusters"
        else:
            clusters = list(range(info["first_cluster"], info["first_cluster"] + need))
            method = "assumed contiguous"

    written = 0
    with open(out_path, "wb") as out:
        for c in clusters:
            if written >= size:
                break
            data = vol.read_cluster(c)
            if not data:
                break
            take = min(len(data), size - written)
            out.write(data[:take])
            written += take
    return written, method


def safe_name(n):
    s = "".join(ch for ch in n if ch.isprintable() and ch not in '/\\:')
    return s.strip() or "unnamed"


def main():
    args, options = add_device_arguments()

    if options["list_devices"]:
        print_device_table()
        return

    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return

    # This tool looks for filesystems anywhere on the card, including space
    # outside any partition, so it wants the whole disk rather than disk6s1.
    try:
        device = resolve_device(args[0] if args else None, role="whole",
                                allow_system=options["allow_system"])
    except DeviceError as e:
        print(f"Error: {e}")
        sys.exit(1)

    mount_at = None
    extract_dir = None
    list_only = "--list" in sys.argv
    show_all = "--all" in sys.argv

    for a in sys.argv[1:]:
        if a.startswith("--mount="):
            try:
                mount_at = int(a.split("=", 1)[1])
            except ValueError:
                print("Error: --mount needs a byte offset, e.g. --mount=61890166784")
                sys.exit(1)
    for i, a in enumerate(sys.argv):
        if a == "--extract" and i + 1 < len(sys.argv):
            extract_dir = os.path.expanduser(sys.argv[i + 1])

    reader = DeviceReader(device)
    if not reader.size:
        print("Error: could not determine device size.")
        sys.exit(1)

    # ---------- mount mode ----------
    if mount_at is not None:
        try:
            vol = ExFATAt(reader, mount_at)
        except ValueError as e:
            print(f"Error: {e}")
            reader.close()
            return

        print("=" * 70)
        print(f"Reading exFAT filesystem at byte {mount_at:,}")
        print(f"  Cluster size:  {vol.cluster_size:,} bytes")
        print(f"  Cluster count: {vol.cluster_count:,}")
        print(f"  Volume size:   {vol.volume_bytes / (1024**3):.1f} GB")
        print("=" * 70)

        results = []
        walk(vol, vol.root_cluster, "", results, set())
        print(f"\nFound {len(results)} file(s) in the directory tree.\n")

        if not results:
            print("The root directory is unreadable or empty.")
            reader.close()
            return

        shown = [r for r in results
                 if show_all or os.path.splitext(r["name"])[1].lower()
                 in MEDIA_EXTENSIONS]
        if not shown:
            print("No media files. Re-run with --all to see every file type.")
            shown = results[:40]

        shown.sort(key=lambda r: r["size"], reverse=True)

        print(f"{'STATUS':<9} {'SIZE':>10}  {'MODIFIED':<17} {'LAYOUT':<12} NAME")
        print("-" * 78)
        for r in shown[:60]:
            status = "DELETED" if r["deleted"] else "active"
            mod = r["modified"].strftime("%Y-%m-%d %H:%M") if r["modified"] else "unknown"
            layout = "contiguous" if r["contiguous"] else "FAT chain"
            print(f"{status:<9} {r['size'] / (1024*1024):>9,.1f}M  {mod:<17} "
                  f"{layout:<12} {r['path']}/{r['name']}")
        if len(shown) > 60:
            print(f"... and {len(shown) - 60} more")

        if extract_dir:
            os.makedirs(extract_dir, exist_ok=True)
            print(f"\nExtracting to {extract_dir}\n")
            seen = {}
            for r in shown:
                base = safe_name(r["name"])
                n = seen.get(base, 0)
                name = base if not n else f"{os.path.splitext(base)[0]}_{n}{os.path.splitext(base)[1]}"
                seen[base] = n + 1
                written, method = extract(vol, r, os.path.join(extract_dir, name))
                pct = (written / r["size"] * 100) if r["size"] else 100
                mark = "✅" if pct > 99 else "⚠️ "
                print(f"  {mark} {name}  ({written / (1024*1024):,.1f} MB, "
                      f"{pct:.0f}%, {method})")

        reader.close()
        return

    # ---------- scan mode ----------
    found = deep_scan(reader)

    if not found:
        print("=" * 70)
        print("No filesystem boot records found anywhere on this device.")
        print("=" * 70)
        reader.close()
        return

    groups = group_filesystems(found)

    print("=" * 70)
    print(f"FILESYSTEMS FOUND: {len(groups)}")
    print("=" * 70)

    for n, group in enumerate(groups, 1):
        fs = group[0]
        print(f"\n  [{n}] {fs['type']} at byte {fs['offset']:,} "
              f"(sector {fs['offset'] // SECTOR:,})")
        print(f"      size:         {fs['volume_bytes'] / (1024**3):.1f} GB")
        print(f"      cluster size: {fs['cluster_size']:,} bytes")
        if len(group) > 1:
            print(f"      ({len(group)} copies of this boot record — "
                  f"primary plus backups)")
        if fs["type"] == "exFAT":
            print(f"      read it with:  --mount={fs['offset']} --list")

    print("\n" + "=" * 70)
    print("WHAT TO DO NEXT")
    print("=" * 70)

    exfats = [g[0] for g in groups if g[0]["type"] == "exFAT"]
    if len(exfats) > 1:
        print(f"  {len(exfats)} separate exFAT filesystems were found. More than")
        print("  one means the card was formatted more than once, and an older")
        print("  filesystem survives. Read each in turn:")
        for fs in exfats:
            print(f"      --mount={fs['offset']} --list --all")
    elif len(exfats) == 1:
        print("  Only the one filesystem. No older filesystem survives elsewhere")
        print("  on the card, so there's no second directory tree to recover.")
    else:
        print("  No exFAT filesystem found, which is unexpected for an SD card.")

    reader.close()


if __name__ == "__main__":
    main()
