#!/usr/bin/env python3
"""
carve.py — Recover files by signature from any drive, whatever its filesystem.

WHY THIS EXISTS
The other tools in this kit read exFAT. This one reads nothing: it ignores
the filesystem completely and looks for the files themselves. That makes it
the only tool here that works on an NTFS or APFS hard drive, on a formatted
partition, or on a drive whose filesystem is too damaged to mount.

The cost of ignoring the filesystem is that filenames, folders and dates are
all gone — they live in the filesystem, not the file. What comes back is the
content, numbered.

HOW IT DECIDES WHERE A FILE ENDS
Cutting a fixed-size block around a signature produces files that are
truncated or padded with whatever followed. Every format here is instead
measured by walking its own internal structure:

    PDF     to the last %%EOF that belongs to it
    DOCX    ZIP end-of-central-directory, cross-checked against the
    XLSX    directory offset it records, then classified by looking at
    PPTX    the names inside
    DOC     OLE2 compound file: walk the sector allocation table
    XLS
    JPEG    segment walk that understands byte stuffing
    PNG     chunk walk to IEND
    GIF     block walk to the trailer
    MP4     box walk
    AVI     RIFF length field

A file that will not parse is skipped rather than written out damaged.

USAGE
    sudo python3 carve.py                          pick a drive from a list
    sudo python3 carve.py /dev/disk4 ~/recovered   name it directly
    sudo python3 carve.py 4 ~/recovered --only=documents
    sudo python3 carve.py ~/drive.img ~/recovered  works on an image too
    python3 carve.py --list-devices

OPTIONS
    --only=documents|images|video   restrict to one family
    --formats=pdf,docx,jpeg         restrict to named formats
    --min-size=N                    skip files under N kilobytes
    --resume                        continue an interrupted run
    --list-devices                  show attached devices and exit
    --allow-system-disk             permit reading the boot drive

The 4 in these examples is only an example. Device numbers are handed out in
the order things are attached, so yours will be different and can change when
you reboot or replug. Run with no device, or --list-devices, to see the real
ones.

Read-only. Never writes to the drive being recovered.
"""

import json
import os
import struct
import sys
import time

# --- shared device selection ------------------------------------------------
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
OVERLAP = 64                    # so a signature spanning two chunks is seen
CHECKPOINT_EVERY = 2 * 1024 ** 3


# ==========================================================================
# Measuring each format
# ==========================================================================

def measure_pdf(data):
    """
    A PDF ends at %%EOF. Incremental saves leave several, so take the last
    one that still belongs to this document — anything after the next %PDF-
    header is a different file.
    """
    if not data.startswith(b"%PDF-"):
        return None

    next_pdf = data.find(b"%PDF-", 5)
    horizon = next_pdf if next_pdf != -1 else len(data)

    end = data.rfind(b"%%EOF", 0, horizon)
    if end == -1:
        return None

    end += 5
    # A trailing newline is conventional; keep it if present.
    while end < len(data) and end < horizon and data[end] in (0x0D, 0x0A):
        end += 1
    return end


def measure_zip(data):
    """
    ZIP archives — which is what DOCX, XLSX and PPTX really are.

    The End Of Central Directory record states where the central directory
    begins and how long it is. Checking that those add up to the position of
    the EOCD itself is a strong signal that this really is one archive and
    not two overlapping fragments.
    """
    if not data.startswith(b"PK\x03\x04"):
        return None

    search_from = len(data)
    while True:
        eocd = data.rfind(b"PK\x05\x06", 0, search_from)
        if eocd == -1:
            return None
        if eocd + 22 > len(data):
            search_from = eocd
            continue

        comment_len = struct.unpack_from("<H", data, eocd + 20)[0]
        cd_size = struct.unpack_from("<I", data, eocd + 12)[0]
        cd_offset = struct.unpack_from("<I", data, eocd + 16)[0]

        # cd_offset is relative to the start of the archive, which is 0 here.
        if cd_offset + cd_size == eocd:
            end = eocd + 22 + comment_len
            return end if end <= len(data) else None

        search_from = eocd


def classify_zip(data, length):
    """Work out whether a ZIP is really a Word, Excel or PowerPoint file."""
    head = data[:min(length, 4 * 1024 * 1024)]
    markers = (
        (b"word/document.xml", "docx"),
        (b"xl/workbook.xml", "xlsx"),
        (b"ppt/presentation.xml", "pptx"),
        (b"content.xml", "odt"),
        (b"META-INF/MANIFEST.MF", "jar"),
    )
    for needle, ext in markers:
        if needle in head:
            if ext == "odt":
                if b"opendocument.spreadsheet" in head:
                    return "ods"
                if b"opendocument.presentation" in head:
                    return "odp"
            return ext
    return "zip"


def measure_ole2(data):
    """
    Legacy .doc / .xls / .ppt, which are OLE2 compound files.

    The header lists the sectors making up the allocation table; the highest
    sector marked as in use gives the length. Anything that doesn't parse
    cleanly is rejected rather than guessed at.
    """
    if not data.startswith(b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"):
        return None
    if len(data) < 512:
        return None

    try:
        sector_shift = struct.unpack_from("<H", data, 0x1E)[0]
        if sector_shift not in (9, 12):
            return None
        sector_size = 1 << sector_shift

        fat_sector_count = struct.unpack_from("<I", data, 0x2C)[0]
        if not 0 < fat_sector_count < 65536:
            return None

        # First 109 FAT sector numbers live in the header itself.
        fat_sectors = []
        for i in range(min(fat_sector_count, 109)):
            n = struct.unpack_from("<I", data, 0x4C + i * 4)[0]
            if n == 0xFFFFFFFF:
                break
            fat_sectors.append(n)

        if not fat_sectors:
            return None

        highest = 0
        entries_per_sector = sector_size // 4

        for fat_sector in fat_sectors:
            base = 512 + fat_sector * sector_size
            if base + sector_size > len(data):
                return None
            for i in range(entries_per_sector):
                value = struct.unpack_from("<I", data, base + i * 4)[0]
                if value != 0xFFFFFFFF:          # FREESECT
                    index = fat_sector * entries_per_sector + i
                    if index > highest:
                        highest = index

        length = 512 + (highest + 1) * sector_size
        return length if 512 < length <= len(data) else None
    except (struct.error, IndexError):
        return None


def classify_ole2(data, length):
    head = data[:min(length, 2 * 1024 * 1024)]
    if b"W\x00o\x00r\x00d\x00D\x00o\x00c\x00u\x00m\x00e\x00n\x00t" in head:
        return "doc"
    if b"W\x00o\x00r\x00k\x00b\x00o\x00o\x00k" in head or b"Book" in head:
        return "xls"
    if b"P\x00o\x00w\x00e\x00r\x00P\x00o\x00i\x00n\x00t" in head:
        return "ppt"
    return "ole"


def measure_jpeg(data):
    """
    Walks the segment structure rather than hunting for the end marker,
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
        if marker in (0x00, 0xFF) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if marker == 0xD9:
            return pos + 2
        if marker == 0xD8:
            return None
        if pos + 4 > n:
            return None
        seg_len = int.from_bytes(data[pos + 2:pos + 4], "big")
        if seg_len < 2:
            return None
        if marker == 0xDA:                      # entropy-coded data follows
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


PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def measure_png(data):
    if not data.startswith(PNG_MAGIC):
        return None
    pos = len(PNG_MAGIC)
    n = len(data)
    while pos + 8 <= n:
        length = struct.unpack_from(">I", data, pos)[0]
        ctype = data[pos + 4:pos + 8]
        if length > 0x7FFFFFFF:
            return None
        pos += 12 + length
        if ctype == b"IEND":
            return pos if pos <= n else None
        if not ctype.isalpha():
            return None
    return None


def measure_gif(data):
    if not (data.startswith(b"GIF87a") or data.startswith(b"GIF89a")):
        return None
    n = len(data)
    pos = 6
    if pos + 7 > n:
        return None
    flags = data[pos + 4]
    pos += 7
    if flags & 0x80:                                   # global colour table
        pos += 3 * (1 << ((flags & 0x07) + 1))

    while pos < n:
        block = data[pos]
        if block == 0x3B:                              # trailer
            return pos + 1
        if block == 0x21:                              # extension
            pos += 2
        elif block == 0x2C:                            # image descriptor
            if pos + 10 > n:
                return None
            local = data[pos + 9]
            pos += 10
            if local & 0x80:
                pos += 3 * (1 << ((local & 0x07) + 1))
            pos += 1                                   # LZW minimum code size
        else:
            return None
        while pos < n:                                 # sub-blocks
            size = data[pos]
            pos += 1
            if size == 0:
                break
            pos += size
    return None


MP4_BRANDS = {
    b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1",
    b"M4V ", b"M4A ", b"qt  ", b"3gp4", b"3gp5", b"3gp6", b"mmp4", b"dash",
    b"MSNV", b"NDAS", b"f4v ", b"XAVC", b"heic", b"mif1",
}


def measure_mp4(data):
    """Walk the top-level box chain from ftyp until it stops making sense."""
    if len(data) < 12 or data[4:8] != b"ftyp":
        return None
    if data[8:12] not in MP4_BRANDS:
        return None

    pos = 0
    n = len(data)
    seen_media = False
    while pos + 8 <= n:
        size = struct.unpack_from(">I", data, pos)[0]
        btype = data[pos + 4:pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > n:
                break
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            break
        if size < header or pos + size > n:
            break
        if not btype.isalnum() and btype not in (b"free", b"skip", b"wide"):
            break
        if btype in (b"mdat", b"moov"):
            seen_media = True
        pos += size

    return pos if seen_media and pos > 1024 else None


def measure_avi(data):
    """RIFF stores its own length four bytes in — the easiest format here."""
    if len(data) < 12 or data[0:4] != b"RIFF" or data[8:12] != b"AVI ":
        return None
    size = struct.unpack_from("<I", data, 4)[0]
    total = size + 8
    return total if 1024 < total <= len(data) else None


def measure_heic(data):
    if len(data) < 12 or data[4:8] != b"ftyp":
        return None
    if data[8:12] not in (b"heic", b"heix", b"mif1", b"heim"):
        return None
    return measure_mp4(data)


# ==========================================================================
# Format registry
# ==========================================================================
# window: how much to read when measuring. Bigger costs time; too small
# truncates large files, so each is sized to its format's realistic maximum.

FORMATS = [
    # name    family      magic                       measure       classify      ext    window
    ("pdf",   "documents", b"%PDF-",                   measure_pdf,  None,        "pdf",  512 * 1024**2),
    ("zip",   "documents", b"PK\x03\x04",              measure_zip,  classify_zip, "zip",  512 * 1024**2),
    ("ole2",  "documents", b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1",
                                                       measure_ole2, classify_ole2, "ole", 256 * 1024**2),
    ("jpeg",  "images",    b"\xFF\xD8\xFF",            measure_jpeg, None,        "jpg",  128 * 1024**2),
    ("png",   "images",    PNG_MAGIC,                  measure_png,  None,        "png",  128 * 1024**2),
    ("gif",   "images",    b"GIF8",                    measure_gif,  None,        "gif",   64 * 1024**2),
    ("heic",  "images",    b"ftyp",                    measure_heic, None,        "heic", 128 * 1024**2),
    ("mp4",   "video",     b"ftyp",                    measure_mp4,  None,        "mp4",   16 * 1024**3),
    ("avi",   "video",     b"RIFF",                    measure_avi,  None,        "avi",   16 * 1024**3),
]

FAMILIES = ("documents", "images", "video")

# ftyp and RIFF sit four bytes into the file, not at the start.
MAGIC_OFFSET = {"mp4": 4, "heic": 4, "avi": 0}


class AlignedReader:
    """Sector-aligned reads, which macOS raw devices require."""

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
            return (struct.unpack("<I", bytes(bs))[0]
                    * struct.unpack("<Q", bytes(bc))[0])
        except Exception:
            return 0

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


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.1f} {unit}"
        n /= 1024.0
    return f"{n:,.1f} TB"


def eta(done, total, started):
    if done <= 0:
        return "estimating"
    rate = done / max(time.time() - started, 0.001)
    remaining = (total - done) / rate if rate else 0
    if remaining > 3600:
        return f"{remaining/3600:.1f} h left"
    if remaining > 60:
        return f"{remaining/60:.0f} min left"
    return f"{remaining:.0f} s left"


def carve(reader, out_dir, active, min_bytes, resume=False):
    device_size = reader.size
    os.makedirs(out_dir, exist_ok=True)
    progress_path = os.path.join(out_dir, ".carve_progress.json")

    offset = 0
    counts = {}
    consumed_to = -1

    if resume and os.path.exists(progress_path):
        try:
            with open(progress_path) as f:
                saved = json.load(f)
            if saved.get("device_size") == device_size:
                offset = saved.get("offset", 0)
                counts = saved.get("counts", {})
                consumed_to = saved.get("consumed_to", -1)
                print(f"  Resuming from {human(offset)} "
                      f"({sum(counts.values())} file(s) already carved).\n")
            else:
                print("  Ignoring the saved position: it was for a different "
                      "drive.\n")
        except (ValueError, OSError):
            pass

    started = time.time()
    last_checkpoint = offset
    total_bytes_written = 0

    print(f"Carving {human(device_size)} for "
          f"{', '.join(sorted({f[1] for f in active}))}.")
    print(f"Writing to {out_dir}\n")
    print("  This reads the whole drive, so a large one takes hours.")
    print("  Interrupting with Ctrl-C is safe; --resume continues.\n")

    try:
        while offset < device_size:
            chunk = reader.read_at(offset, min(SCAN_CHUNK, device_size - offset))
            if not chunk:
                break

            hits = []
            for name, family, magic, measure, classify, ext, window in active:
                start_at = 0
                shift = MAGIC_OFFSET.get(name, 0)
                while True:
                    idx = chunk.find(magic, start_at)
                    if idx == -1:
                        break
                    start_at = idx + 1
                    begin = idx - shift
                    if begin >= 0:
                        hits.append((offset + begin, name, measure,
                                     classify, ext, window))

            hits.sort()

            for start, name, measure, classify, ext, window in hits:
                if start < consumed_to:
                    continue          # inside a file already written out

                data = reader.read_at(start, min(window, device_size - start))
                if not data:
                    continue

                try:
                    length = measure(data)
                except Exception:
                    length = None

                if not length or length < min_bytes:
                    continue

                if classify:
                    try:
                        ext = classify(data, length) or ext
                    except Exception:
                        pass

                counts[ext] = counts.get(ext, 0) + 1
                family_dir = os.path.join(out_dir, ext)
                os.makedirs(family_dir, exist_ok=True)
                out_path = os.path.join(family_dir,
                                        f"carved_{counts[ext]:05d}.{ext}")
                with open(out_path, "wb") as out:
                    out.write(data[:length])

                consumed_to = start + length
                total_bytes_written += length
                print(f"  {ext:>5}  carved_{counts[ext]:05d}.{ext:<5} "
                      f"{human(length):>10}   at {human(start)}")

            offset += len(chunk) - OVERLAP if len(chunk) > OVERLAP else len(chunk)

            if offset - last_checkpoint >= CHECKPOINT_EVERY:
                last_checkpoint = offset
                try:
                    with open(progress_path, "w") as f:
                        json.dump({"device_size": device_size,
                                   "offset": offset, "counts": counts,
                                   "consumed_to": consumed_to}, f)
                except OSError:
                    pass

            done = min(offset, device_size)
            print(f"  {human(done)} / {human(device_size)} — "
                  f"{sum(counts.values())} file(s) — {eta(done, device_size, started)}",
                  end="\r", flush=True)

    except KeyboardInterrupt:
        print("\n\n  Stopped. Re-run with --resume to continue "
              "from here.")
        try:
            with open(progress_path, "w") as f:
                json.dump({"device_size": device_size, "offset": offset,
                           "counts": counts, "consumed_to": consumed_to}, f)
        except OSError:
            pass
        return counts, total_bytes_written

    if os.path.exists(progress_path):
        try:
            os.remove(progress_path)
        except OSError:
            pass

    return counts, total_bytes_written


def report(counts, total_bytes, out_dir):
    print("\n\n" + "=" * 70)
    print("RESULT")
    print("=" * 70)

    if not counts:
        print("  Nothing recovered.\n")
        print("  On a mechanical hard drive that usually means the region was")
        print("  overwritten. On an SSD it may mean TRIM has already discarded")
        print("  the deleted blocks, which is permanent and affects every")
        print("  recovery tool equally.")
        return

    total = sum(counts.values())
    print(f"  {total} file(s), {human(total_bytes)}, in {out_dir}\n")
    for ext, n in sorted(counts.items(), key=lambda x: -x[1]):
        print(f"    {ext:>6}   {n:>6}")

    print("\n  Filenames, folders and dates are not recoverable this way —")
    print("  they live in the filesystem, not in the files. Sort by opening")
    print("  them; documents usually name themselves on the first page.")


def main():
    args, options = add_device_arguments()

    if options["list_devices"]:
        print_device_table()
        return

    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return

    only = None
    formats = None
    min_kb = 4
    resume = "--resume" in sys.argv

    for a in sys.argv[1:]:
        if a.startswith("--only="):
            only = a.split("=", 1)[1].strip().lower()
        elif a.startswith("--formats="):
            formats = {x.strip().lower() for x in a.split("=", 1)[1].split(",")}
        elif a.startswith("--min-size="):
            try:
                min_kb = float(a.split("=", 1)[1])
            except ValueError:
                pass

    if only and only not in FAMILIES:
        print(f"Error: --only must be one of {', '.join(FAMILIES)} "
              f"(got '{only}').")
        sys.exit(1)

    active = FORMATS
    if only:
        active = [f for f in active if f[1] == only]
    if formats:
        unknown = formats - {f[0] for f in FORMATS}
        if unknown:
            print(f"Error: unknown format(s): {', '.join(sorted(unknown))}")
            print(f"Known: {', '.join(f[0] for f in FORMATS)}")
            sys.exit(1)
        active = [f for f in active if f[0] in formats]

    if not active:
        print("Error: no formats selected.")
        sys.exit(1)

    device_token = None
    out_dir = None
    for arg in args:
        expanded = os.path.expanduser(arg)
        is_device = (arg.startswith("/dev/")
                     or (os.path.exists(expanded) and not os.path.isdir(expanded)))
        if device_token is None and is_device:
            device_token = arg
        elif device_token is None and arg.replace("disk", "").replace(
                "r", "").split("s")[0].isdigit():
            device_token = arg
        elif out_dir is None:
            out_dir = expanded

    if not out_dir:
        print("Error: an output folder is needed, e.g.")
        print("    sudo python3 carve.py /dev/disk4 ~/recovered")
        print("\nNever write the output onto the drive you are recovering.")
        sys.exit(1)

    try:
        device = resolve_device(device_token, role="any",
                                allow_system=options["allow_system"])
    except DeviceError as e:
        print(f"Error: {e}")
        sys.exit(1)

    real_out = os.path.realpath(out_dir)
    if real_out.startswith("/Volumes/") or real_out.startswith("/media/"):
        print("  ⚠️  The output folder looks like it is on a removable drive.")
        print("      If that is the drive being recovered, stop: writing to it")
        print("      destroys what you are trying to get back.\n")

    reader = AlignedReader(device)
    if not reader.size:
        print("Error: could not determine the size of that device.")
        sys.exit(1)

    counts, total_bytes = carve(reader, out_dir, active,
                                int(min_kb * 1024), resume)
    report(counts, total_bytes, out_dir)
    reader.close()


if __name__ == "__main__":
    main()
