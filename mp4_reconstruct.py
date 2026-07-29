#!/usr/bin/env python3
"""
mp4_reconstruct.py — Rebuild MP4 files by working BACKWARDS from the index.

Every previous attempt worked forwards: start at a file header (ftyp) and
walk through boxes hoping to reach the index (moov). That fails whenever
the data in between is damaged or fragmented.

This works the other way round. A moov atom states exactly where its frames
live and how many bytes they occupy. From that we can CALCULATE where the
file must have started, then check whether an ftyp header actually sits at
that calculated position. If it does, that's not a guess — the index and
the header independently agree on the same boundary.

It also reports what each surviving index DESCRIBES: duration, resolution,
and recording date. Even where the frames are gone, that tells you exactly
which videos were on the card and when they were shot.

USAGE:
    sudo python3 mp4_reconstruct.py                  pick from a list
    sudo python3 mp4_reconstruct.py /dev/rdisk6s1    name it directly
    sudo python3 mp4_reconstruct.py 6s1 --rebuild ~/Downloads/rebuilt
    python3 mp4_reconstruct.py --list-devices        show what's attached

The 6 in these examples is only an example. Device numbers are handed out in
the order things are attached, so yours will be different and can change when
you reboot or replug the card. Run with no device, or --list-devices, to see
the real ones.

Read-only on the card.
"""

import sys
import os
import struct
from datetime import datetime, timedelta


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
COPY_CHUNK = 8 * 1024 * 1024
MAX_MOOV = 256 * 1024 * 1024
MATCH_TOLERANCE = 64 * 1024          # calculated start must be nearly exact
MP4_EPOCH = datetime(1904, 1, 1)

KNOWN_BRANDS = {
    b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42",
    b"avc1", b"M4V ", b"M4A ", b"qt  ", b"3gp4", b"3gp5", b"3gp6",
    b"mmp4", b"dash", b"MSNV", b"NDAS", b"f4v ", b"XAVC",
}
CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}


class AlignedReader:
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


# ---------- MP4 structure parsing ----------

def iter_boxes(data, start, end, depth=0):
    """Yield (type, payload_start, payload_end) walking a box tree in memory."""
    offset = start
    while offset + 8 <= end and depth < 8:
        size = int.from_bytes(data[offset:offset + 4], "big")
        btype = data[offset + 4:offset + 8]
        hlen = 8
        if size == 1:
            if offset + 16 > end:
                break
            size = int.from_bytes(data[offset + 8:offset + 16], "big")
            hlen = 16
        elif size == 0:
            size = end - offset
        if size < hlen or offset + size > end:
            break

        yield btype, offset + hlen, offset + size

        if btype in CONTAINERS:
            yield from iter_boxes(data, offset + hlen, offset + size, depth + 1)

        offset += size


def parse_moov(data):
    """Extract everything we need from a moov atom held in memory."""
    info = {
        "duration": None, "created": None, "width": None, "height": None,
        "chunk_offsets": [], "sample_total": 0, "tracks": 0, "codecs": set(),
    }

    for btype, ps, pe in iter_boxes(data, 0, len(data)):
        payload = data[ps:pe]

        if btype == b"mvhd" and len(payload) >= 20:
            version = payload[0]
            try:
                if version == 1:
                    created = struct.unpack_from(">Q", payload, 4)[0]
                    timescale = struct.unpack_from(">I", payload, 20)[0]
                    duration = struct.unpack_from(">Q", payload, 24)[0]
                else:
                    created = struct.unpack_from(">I", payload, 4)[0]
                    timescale = struct.unpack_from(">I", payload, 12)[0]
                    duration = struct.unpack_from(">I", payload, 16)[0]
                if timescale:
                    info["duration"] = duration / timescale
                if 0 < created < 4_000_000_000:
                    info["created"] = MP4_EPOCH + timedelta(seconds=created)
            except struct.error:
                pass

        elif btype == b"tkhd" and len(payload) >= 84:
            version = payload[0]
            base = 84 if version == 1 else 76
            if len(payload) >= base + 8:
                try:
                    w = struct.unpack_from(">I", payload, base)[0] >> 16
                    h = struct.unpack_from(">I", payload, base + 4)[0] >> 16
                    if w > 0 and h > 0:
                        info["width"], info["height"] = w, h
                except struct.error:
                    pass

        elif btype == b"trak":
            info["tracks"] += 1

        elif btype in (b"stco", b"co64") and len(payload) >= 8:
            count = struct.unpack_from(">I", payload, 4)[0]
            is64 = (btype == b"co64")
            esz = 8 if is64 else 4
            fmt = ">Q" if is64 else ">I"
            usable = min(count, (len(payload) - 8) // esz)
            for i in range(usable):
                info["chunk_offsets"].append(
                    struct.unpack_from(fmt, payload, 8 + i * esz)[0])

        elif btype == b"stsz" and len(payload) >= 12:
            uniform = struct.unpack_from(">I", payload, 4)[0]
            count = struct.unpack_from(">I", payload, 8)[0]
            if uniform:
                info["sample_total"] += uniform * count
            else:
                usable = min(count, (len(payload) - 12) // 4)
                for i in range(usable):
                    info["sample_total"] += struct.unpack_from(
                        ">I", payload, 12 + i * 4)[0]

        elif btype == b"stsd" and len(payload) >= 16:
            # codec fourcc sits at the start of the sample entry
            info["codecs"].add(payload[12:16].decode("ascii", "replace").strip())

    return info


# ---------- Scanning ----------

def scan(reader):
    """Find every ftyp header and moov atom on the device."""
    ftyps, moovs = [], []
    offset = 0
    carry = b""
    carry_offset = 0
    size = reader.size

    print(f"Scanning {size / (1024**3):.1f} GB for headers and indexes...\n")

    while offset < size:
        chunk = reader.read_at(offset, min(SCAN_CHUNK, size - offset))
        if not chunk:
            break
        data = carry + chunk
        data_start = carry_offset if carry else offset

        pos = 0
        while True:
            i = data.find(b"ftyp", pos)
            if i == -1:
                break
            pos = i + 1
            bs = i - 4
            if bs < 0 or i + 8 > len(data):
                continue
            bsize = int.from_bytes(data[bs:bs + 4], "big")
            if 8 <= bsize <= 256 and data[i + 4:i + 8] in KNOWN_BRANDS:
                ftyps.append((data_start + bs, bsize))

        pos = 0
        while True:
            i = data.find(b"moov", pos)
            if i == -1:
                break
            pos = i + 1
            bs = i - 4
            if bs < 0 or i + 12 > len(data):
                continue
            bsize = int.from_bytes(data[bs:bs + 4], "big")
            if 8 <= bsize <= MAX_MOOV and b"mvhd" in data[i + 4:i + 12]:
                moovs.append((data_start + bs, bsize))

        carry = data[-16:]
        carry_offset = offset + len(chunk) - 16
        offset += len(chunk)
        print(f"  {offset / (1024**3):>6.1f} / {size / (1024**3):.1f} GB — "
              f"ftyp:{len(ftyps)}  moov:{len(moovs)}", end="\r", flush=True)

    print("\n")
    return sorted(set(ftyps)), sorted(set(moovs))


def reconstruct(reader, ftyps, moovs):
    ftyp_positions = sorted(p for p, _ in ftyps)
    results = []

    print("Reading each index and calculating where its file began...\n")

    for idx, (moov_pos, moov_size) in enumerate(moovs, 1):
        raw = reader.read_at(moov_pos, moov_size)
        if len(raw) < 16:
            continue

        try:
            info = parse_moov(raw[8:])
        except Exception:
            continue

        if not info["chunk_offsets"] or not info["sample_total"]:
            results.append({"moov_pos": moov_pos, "info": info,
                            "start": None, "reason": "index has no frame table"})
            continue

        # Where the frames sat in the ORIGINAL file
        data_start = min(info["chunk_offsets"])
        implied_mdat_end = data_start + info["sample_total"]

        # Therefore the file must have begun here:
        implied_start = moov_pos - implied_mdat_end

        # Does a real ftyp header sit at that calculated position?
        match = None
        for p in ftyp_positions:
            if abs(p - implied_start) <= MATCH_TOLERANCE:
                if match is None or abs(p - implied_start) < abs(match - implied_start):
                    match = p
            if p > implied_start + MATCH_TOLERANCE:
                break

        # Independent confirmation: the index says frame data begins at
        # data_start bytes into the file, so the mdat box TYPE should sit
        # exactly 4 bytes before that. If it does, the header and the index
        # agree on the layout and this isn't a coincidental match.
        verified = False
        if match is not None and data_start >= 8:
            probe = reader.read_at(match + data_start - 4, 4)
            verified = probe in (b"mdat", b"idat")
            if not verified:
                match = None

        results.append({
            "moov_pos": moov_pos, "moov_size": moov_size, "info": info,
            "implied_start": implied_start, "start": match,
            "verified": verified,
            "reason": None if match else "no file header at the calculated position",
        })

        print(f"  index {idx}/{len(moovs)} examined", end="\r", flush=True)

    print("\n")
    return results


def report(results):
    confirmed = [r for r in results if r["start"] is not None]
    orphaned = [r for r in results if r["start"] is None]

    print("=" * 70)
    print("WHAT THE SURVIVING INDEXES DESCRIBE")
    print("=" * 70)

    described = [r for r in results if r["info"].get("duration")]
    if described:
        total = sum(r["info"]["duration"] for r in described)
        print(f"  {len(described)} index(es) describe real recordings, "
              f"{total/60:.0f} minutes of footage in total.\n")

        print(f"  {'DURATION':>9}  {'RESOLUTION':<12} {'CODEC':<8} "
              f"{'RECORDED':<17} STATUS")
        print("  " + "-" * 71)
        for r in sorted(described,
                        key=lambda x: x["info"]["duration"], reverse=True)[:25]:
            i = r["info"]
            m, s = divmod(int(i["duration"]), 60)
            res = f"{i['width']}x{i['height']}" if i["width"] else "unknown"
            codec = ",".join(sorted(c for c in i["codecs"] if c)) or "?"
            when = i["created"].strftime("%Y-%m-%d %H:%M") if i["created"] else "unknown"
            status = "RECOVERABLE" if r["start"] is not None else "data gone"
            print(f"  {m:>5}m{s:02d}s  {res:<12} {codec[:8]:<8} "
                  f"{when:<17} {status}")
        if len(described) > 25:
            print(f"  ... and {len(described) - 25} more")

    print("\n" + "=" * 70)
    print("RESULT")
    print("=" * 70)
    print(f"  Indexes whose file start was CONFIRMED: {len(confirmed)}")
    print(f"  Indexes with no matching file start:    {len(orphaned)}")

    if confirmed:
        print("\n  Confirmed means the index and a real file header independently")
        print("  agree on the same boundary. Rebuild them with:")
        print("      --rebuild ~/Downloads/rebuilt")
    else:
        print("\n  Not one index lines up with a surviving file header.")
        print("  The indexes describe recordings whose frame data has been")
        print("  overwritten. The recordings existed; the bytes no longer do.")
        print("  No software can recover data that isn't physically present,")
        print("  which is why the paid tools would stop here too.")

    return confirmed


def rebuild(reader, confirmed, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    print(f"\nRebuilding into {out_dir}\n")
    saved = 0

    for r in confirmed:
        start = r["start"]
        end = r["moov_pos"] + r["moov_size"]
        length = end - start
        if length <= 0 or length > 64 * 1024 ** 3:
            continue

        saved += 1
        i = r["info"]
        dur = int(i["duration"] or 0)
        name = f"rebuilt_{saved:03d}"
        if i["created"]:
            name += "_" + i["created"].strftime("%Y%m%d_%H%M%S")
        if dur:
            name += f"_{dur//60}m{dur%60:02d}s"
        path = os.path.join(out_dir, name + ".mp4")

        written = 0
        with open(path, "wb") as out:
            while written < length:
                buf = reader.read_at(start + written,
                                     min(COPY_CHUNK, length - written))
                if not buf:
                    break
                out.write(buf)
                written += len(buf)

        print(f"  ✅ {os.path.basename(path)}  ({written / (1024*1024):,.1f} MB)")

    print(f"\n  Rebuilt {saved} file(s).")


def main():
    args, options = add_device_arguments()

    if options["list_devices"]:
        print_device_table()
        return

    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return

    rebuild_dir = None
    for i, a in enumerate(sys.argv):
        if a == "--rebuild" and i + 1 < len(sys.argv):
            rebuild_dir = os.path.expanduser(sys.argv[i + 1])

    # The folder after --rebuild looks positional, so remove it before
    # deciding which remaining argument names the device.
    if rebuild_dir is not None:
        args = [a for a in args if os.path.expanduser(a) != rebuild_dir]

    try:
        device = resolve_device(args[0] if args else None, role="any",
                                allow_system=options["allow_system"])
    except DeviceError as e:
        print(f"Error: {e}")
        sys.exit(1)

    reader = AlignedReader(device)
    if not reader.size:
        print("Error: could not determine device size.")
        sys.exit(1)

    ftyps, moovs = scan(reader)
    print(f"Found {len(ftyps)} file header(s) and {len(moovs)} index(es).\n")

    if not moovs:
        print("No indexes found; nothing to reconstruct.")
        reader.close()
        return

    results = reconstruct(reader, ftyps, moovs)
    confirmed = report(results)

    if rebuild_dir and confirmed:
        rebuild(reader, confirmed, rebuild_dir)

    reader.close()


if __name__ == "__main__":
    main()
