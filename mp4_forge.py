#!/usr/bin/env python3
"""
mp4_forge.py — Build valid MP4 files around surviving index atoms.

THE PROBLEM WITH EVERY PREVIOUS APPROACH
Carving needs an intact ftyp header AND an intact box chain.
Salvaging needs the right ftyp/moov pairing.
Reconstruction needs a surviving ftyp at the calculated position.

On a damaged card, the ftyp and the mdat box header are often the first
things destroyed — they sit at the very start of the file, which is
exactly where a new recording begins overwriting.

THE INSIGHT
A moov atom tells us two things precisely:
  - data_start   : the byte offset where frame data began in its file
  - sample_total : how many bytes of frame data there were

And moov is written immediately AFTER the frames. So on the card, the
frame data must occupy exactly:

    [ moov_position - sample_total , moov_position )

We don't need the original header to survive — we can SYNTHESISE a
replacement of exactly the right size, so the offsets inside the moov
still land on the correct bytes. The rebuilt file is byte-correct where
it matters and structurally valid everywhere else.

CONFIDENCE
  HIGH   an ftyp sits at the calculated file start (independent agreement)
  MEDIUM an mdat box header sits where the index implies it should
  LOW    neither survives, but the frame region holds real-looking data

USAGE
    sudo python3 mp4_forge.py                     pick from a list
    sudo python3 mp4_forge.py /dev/rdisk6s1       name it directly
    sudo python3 mp4_forge.py 6s1 --build ~/Downloads/forged
    sudo python3 mp4_forge.py 6s1 --build ~/Downloads/forged --min-confidence=low
    python3 mp4_forge.py --list-devices           show what's attached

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
MP4_EPOCH = datetime(1904, 1, 1)
ENTROPY_SAMPLE = 64 * 1024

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


def iter_boxes(data, start, end, depth=0):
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
    info = {"duration": None, "created": None, "width": None, "height": None,
            "chunk_offsets": [], "sample_total": 0, "tracks": 0}

    for btype, ps, pe in iter_boxes(data, 0, len(data)):
        p = data[ps:pe]

        if btype == b"mvhd" and len(p) >= 20:
            try:
                if p[0] == 1:
                    created = struct.unpack_from(">Q", p, 4)[0]
                    ts = struct.unpack_from(">I", p, 20)[0]
                    dur = struct.unpack_from(">Q", p, 24)[0]
                else:
                    created = struct.unpack_from(">I", p, 4)[0]
                    ts = struct.unpack_from(">I", p, 12)[0]
                    dur = struct.unpack_from(">I", p, 16)[0]
                if ts:
                    info["duration"] = dur / ts
                if 0 < created < 4_000_000_000:
                    info["created"] = MP4_EPOCH + timedelta(seconds=created)
            except struct.error:
                pass

        elif btype == b"tkhd" and len(p) >= 84:
            base = 84 if p[0] == 1 else 76
            if len(p) >= base + 8:
                try:
                    w = struct.unpack_from(">I", p, base)[0] >> 16
                    h = struct.unpack_from(">I", p, base + 4)[0] >> 16
                    if 0 < w < 20000 and 0 < h < 20000:
                        info["width"], info["height"] = w, h
                except struct.error:
                    pass

        elif btype == b"trak":
            info["tracks"] += 1

        elif btype in (b"stco", b"co64") and len(p) >= 8:
            count = struct.unpack_from(">I", p, 4)[0]
            is64 = (btype == b"co64")
            esz, fmt = (8, ">Q") if is64 else (4, ">I")
            for i in range(min(count, (len(p) - 8) // esz)):
                info["chunk_offsets"].append(
                    struct.unpack_from(fmt, p, 8 + i * esz)[0])

        elif btype == b"stsz" and len(p) >= 12:
            uniform = struct.unpack_from(">I", p, 4)[0]
            count = struct.unpack_from(">I", p, 8)[0]
            if uniform:
                info["sample_total"] += uniform * count
            else:
                for i in range(min(count, (len(p) - 12) // 4)):
                    info["sample_total"] += struct.unpack_from(">I", p, 12 + i * 4)[0]

    return info


def scan(reader):
    """Locate every moov index and ftyp header on the device."""
    moovs, ftyps = [], []
    offset, carry, carry_off = 0, b"", 0
    size = reader.size

    print(f"Scanning {size / (1024**3):.1f} GB for index atoms...\n")

    while offset < size:
        chunk = reader.read_at(offset, min(SCAN_CHUNK, size - offset))
        if not chunk:
            break
        data = carry + chunk
        base = carry_off if carry else offset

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
                moovs.append((base + bs, bsize))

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
                ftyps.append(base + bs)

        carry = data[-16:]
        carry_off = offset + len(chunk) - 16
        offset += len(chunk)
        print(f"  {offset / (1024**3):>6.1f} / {size / (1024**3):.1f} GB — "
              f"moov:{len(moovs)}  ftyp:{len(ftyps)}", end="\r", flush=True)

    print("\n")
    return sorted(set(moovs)), sorted(set(ftyps))


def region_looks_like_data(reader, start, length):
    """
    Cheap sanity check that a region holds real content rather than
    zeroes or a single repeated byte. Samples a few windows.
    """
    if length <= 0:
        return False, 0.0

    probes = []
    for frac in (0.0, 0.25, 0.5, 0.75):
        off = start + int(length * frac)
        probes.append(reader.read_at(off, min(ENTROPY_SAMPLE, length)))

    nonzero_total = 0
    byte_total = 0
    distinct = set()

    for probe in probes:
        if not probe:
            continue
        byte_total += len(probe)
        nonzero_total += sum(1 for b in probe if b != 0)
        distinct.update(probe[:4096])

    if byte_total == 0:
        return False, 0.0

    nonzero_ratio = nonzero_total / byte_total
    variety = len(distinct) / 256.0

    # Real compressed video is dense and varied
    return (nonzero_ratio > 0.5 and variety > 0.3), nonzero_ratio


def synth_preamble(data_start, mdat_payload_size):
    """
    Build a replacement header of EXACTLY data_start bytes, ending with an
    mdat box header. This makes the frame data land at precisely the offset
    the moov's chunk tables expect.
    """
    if data_start < 16:
        return None

    ftyp_size = data_start - 8
    if ftyp_size < 16:
        return None

    ftyp = bytearray(ftyp_size)
    struct.pack_into(">I", ftyp, 0, ftyp_size)
    ftyp[4:8] = b"ftyp"
    ftyp[8:12] = b"isom"
    struct.pack_into(">I", ftyp, 12, 0x200)
    # Pad the remainder with compatible-brand entries
    pos = 16
    for brand in (b"isom", b"iso2", b"avc1", b"mp41"):
        if pos + 4 > ftyp_size:
            break
        ftyp[pos:pos + 4] = brand
        pos += 4
    while pos + 4 <= ftyp_size:
        ftyp[pos:pos + 4] = b"isom"
        pos += 4

    mdat_header = struct.pack(">I", mdat_payload_size + 8) + b"mdat"
    return bytes(ftyp) + mdat_header


def analyse(reader, moovs, ftyps):
    ftyp_set = set(ftyps)
    results = []

    print("Reading each index and locating its frame data...\n")

    for n, (moov_pos, moov_size) in enumerate(moovs, 1):
        raw = reader.read_at(moov_pos, moov_size)
        if len(raw) < 16:
            continue
        try:
            info = parse_moov(raw[8:])
        except Exception:
            continue

        if not info["chunk_offsets"] or info["sample_total"] <= 0:
            continue

        data_start = min(info["chunk_offsets"])
        total = info["sample_total"]

        # Frames must end exactly where the index begins
        frame_start = moov_pos - total
        implied_file_start = frame_start - data_start

        if frame_start < 0 or implied_file_start < 0:
            continue
        if total > reader.size:
            continue

        # --- confidence signals ---
        has_ftyp = implied_file_start in ftyp_set
        if not has_ftyp:
            probe = reader.read_at(implied_file_start, 8)
            has_ftyp = len(probe) == 8 and probe[4:8] == b"ftyp"

        mdat_probe = reader.read_at(frame_start - 8, 8)
        has_mdat = len(mdat_probe) == 8 and mdat_probe[4:8] == b"mdat"

        plausible, density = region_looks_like_data(reader, frame_start, total)

        if has_ftyp and has_mdat:
            confidence = "HIGH"
        elif has_ftyp or has_mdat:
            confidence = "MEDIUM"
        elif plausible:
            confidence = "LOW"
        else:
            confidence = "EMPTY"

        results.append({
            "moov_pos": moov_pos, "moov_size": moov_size, "info": info,
            "data_start": data_start, "total": total,
            "frame_start": frame_start, "file_start": implied_file_start,
            "has_ftyp": has_ftyp, "has_mdat": has_mdat,
            "density": density, "confidence": confidence,
        })

        print(f"  index {n}/{len(moovs)} analysed", end="\r", flush=True)

    print("\n")
    return results


def report(results):
    order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "EMPTY": 3}
    counts = {}
    for r in results:
        counts[r["confidence"]] = counts.get(r["confidence"], 0) + 1

    print("=" * 74)
    print("RECORDINGS DESCRIBED BY SURVIVING INDEXES")
    print("=" * 74)

    if not results:
        print("  No usable indexes found.")
        return []

    shown = sorted(results, key=lambda r: (order[r["confidence"]], -r["total"]))

    print(f"  {'CONF':<7} {'DURATION':>9}  {'SIZE':>9}  {'RESOLUTION':<11} "
          f"{'RECORDED':<17}")
    print("  " + "-" * 66)
    for r in shown[:30]:
        i = r["info"]
        dur = ""
        if i["duration"]:
            m, s = divmod(int(i["duration"]), 60)
            dur = f"{m}m{s:02d}s"
        res = f"{i['width']}x{i['height']}" if i["width"] else "unknown"
        when = i["created"].strftime("%Y-%m-%d %H:%M") if i["created"] else "unknown"
        print(f"  {r['confidence']:<7} {dur:>9}  "
              f"{r['total'] / (1024*1024):>7,.0f}MB  {res:<11} {when:<17}")

    if len(shown) > 30:
        print(f"  ... and {len(shown) - 30} more")

    print("\n" + "=" * 74)
    print("CONFIDENCE BREAKDOWN")
    print("=" * 74)
    for level in ("HIGH", "MEDIUM", "LOW", "EMPTY"):
        if level in counts:
            print(f"  {level:<8} {counts[level]:>4}")

    print()
    if counts.get("HIGH") or counts.get("MEDIUM"):
        print("  HIGH/MEDIUM means surviving structures independently agree")
        print("  with the index about where this file sat. Build them with:")
        print("      --build ~/Downloads/forged")
    elif counts.get("LOW"):
        print("  Only LOW confidence results. The frame regions hold real-looking")
        print("  data but nothing corroborates the boundary. Worth attempting:")
        print("      --build ~/Downloads/forged --min-confidence=low")
    else:
        print("  Every index points at a region that is empty or overwritten.")
        print("  The recordings existed but their frames are physically gone.")

    return shown


def build(reader, results, out_dir, min_confidence):
    order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "EMPTY": 3}
    threshold = order[min_confidence.upper()]
    chosen = [r for r in results if order[r["confidence"]] <= threshold]

    if not chosen:
        print(f"\nNothing at {min_confidence.upper()} confidence or better.")
        return

    os.makedirs(out_dir, exist_ok=True)
    print(f"\nForging {len(chosen)} file(s) into {out_dir}\n")

    made = 0
    for r in sorted(chosen, key=lambda x: (order[x["confidence"]], -x["total"])):
        preamble = synth_preamble(r["data_start"], r["total"])
        if preamble is None:
            continue

        i = r["info"]
        made += 1
        name = f"forged_{made:03d}_{r['confidence'].lower()}"
        if i["created"]:
            name += "_" + i["created"].strftime("%Y%m%d_%H%M%S")
        if i["duration"]:
            d = int(i["duration"])
            name += f"_{d//60}m{d%60:02d}s"
        path = os.path.join(out_dir, name + ".mp4")

        with open(path, "wb") as out:
            out.write(preamble)

            written = 0
            while written < r["total"]:
                buf = reader.read_at(r["frame_start"] + written,
                                     min(COPY_CHUNK, r["total"] - written))
                if not buf:
                    break
                out.write(buf)
                written += len(buf)

            moov = reader.read_at(r["moov_pos"], r["moov_size"])
            out.write(moov)

        size_mb = (len(preamble) + r["total"] + r["moov_size"]) / (1024 * 1024)
        print(f"  {os.path.basename(path)}  ({size_mb:,.1f} MB)")

    print(f"\n  Forged {made} file(s).")
    print("  Check them with validate_mp4.py, then try the VALID ones in VLC.")


def main():
    args, options = add_device_arguments()

    if options["list_devices"]:
        print_device_table()
        return

    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return

    out_dir = None
    min_conf = "medium"

    for n, a in enumerate(sys.argv):
        if a == "--build" and n + 1 < len(sys.argv):
            out_dir = os.path.expanduser(sys.argv[n + 1])
        if a.startswith("--min-confidence="):
            min_conf = a.split("=", 1)[1]

    if min_conf.upper() not in ("HIGH", "MEDIUM", "LOW", "EMPTY"):
        print(f"Error: --min-confidence must be high, medium, low or empty "
              f"(got '{min_conf}').")
        sys.exit(1)

    # The folder after --build looks positional, so remove it before
    # deciding which remaining argument names the device.
    if out_dir is not None:
        args = [a for a in args if os.path.expanduser(a) != out_dir]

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

    moovs, ftyps = scan(reader)
    print(f"Found {len(moovs)} index atom(s) and {len(ftyps)} file header(s).\n")

    if not moovs:
        print("No indexes found; nothing to build from.")
        reader.close()
        return

    results = analyse(reader, moovs, ftyps)
    ordered = report(results)

    if out_dir:
        build(reader, ordered, out_dir, min_conf)

    reader.close()


if __name__ == "__main__":
    main()
