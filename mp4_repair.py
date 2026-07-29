#!/usr/bin/env python3
"""
mp4_repair.py — Repair recovered MP4s whose index is present but unreachable.

THE SITUATION THIS FIXES
A recovered file can contain a perfectly good moov index and still be
unplayable, because players walk the box chain forward from byte 0. If any
box in between has a corrupt size field, the walk derails and never reaches
the index — so the player reports "no index" even though it's right there.

WHAT THIS DOES
  1. Finds the moov atom by scanning the file directly, not by walking.
  2. Reads from it where frame data began (data_start) and how many bytes
     of frames there were (sample_total).
  3. Since moov is written straight after the frames, the frames must be
     the sample_total bytes immediately preceding it.
  4. Writes a NEW file: a synthetic header of exactly data_start bytes
     ending in a correct mdat box header, then the frames, then the moov.

Because the replacement header is exactly the original size, every offset
inside the index still points at the right byte. The frame data is copied
untouched.

USAGE
    python3 mp4_repair.py ~/Downloads/rebuilt/somefile.mp4
    python3 mp4_repair.py ~/Downloads/rebuilt            (repairs whole folder)
    python3 mp4_repair.py ~/Downloads/rebuilt --out ~/Downloads/repaired

No sudo needed. Originals are never modified.
"""

import sys
import os
import struct

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}
SCAN_CHUNK = 16 * 1024 * 1024
COPY_CHUNK = 8 * 1024 * 1024
MAX_MOOV = 256 * 1024 * 1024


def find_moov(f, size):
    """
    Locate the moov atom by scanning, independent of the box chain.
    Returns (offset, size) or None.
    """
    candidates = []
    offset = 0
    carry = b""
    carry_off = 0

    while offset < size:
        f.seek(offset)
        chunk = f.read(min(SCAN_CHUNK, size - offset))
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
                candidates.append((base + bs, bsize))

        carry = data[-16:]
        carry_off = offset + len(chunk) - 16
        offset += len(chunk)

    if not candidates:
        return None

    # Prefer the largest that fits inside the file
    valid = [(o, s) for o, s in candidates if o + s <= size]
    if valid:
        return max(valid, key=lambda x: x[1])
    return max(candidates, key=lambda x: x[1])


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
    info = {"duration": None, "chunk_offsets": [], "sample_total": 0}

    for btype, ps, pe in iter_boxes(data, 0, len(data)):
        p = data[ps:pe]

        if btype == b"mvhd" and len(p) >= 20:
            try:
                if p[0] == 1:
                    ts = struct.unpack_from(">I", p, 20)[0]
                    dur = struct.unpack_from(">Q", p, 24)[0]
                else:
                    ts = struct.unpack_from(">I", p, 12)[0]
                    dur = struct.unpack_from(">I", p, 16)[0]
                if ts:
                    info["duration"] = dur / ts
            except struct.error:
                pass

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


def synth_preamble(data_start, mdat_payload):
    """Build a header of EXACTLY data_start bytes ending in an mdat header."""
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
    pos = 16
    for brand in (b"isom", b"iso2", b"avc1", b"mp41"):
        if pos + 4 > ftyp_size:
            break
        ftyp[pos:pos + 4] = brand
        pos += 4
    while pos + 4 <= ftyp_size:
        ftyp[pos:pos + 4] = b"isom"
        pos += 4

    return bytes(ftyp) + struct.pack(">I", mdat_payload + 8) + b"mdat"


def chain_reaches_moov(f, size, moov_offset):
    """Does a forward box walk actually reach the moov?"""
    offset = 0
    while offset < size:
        f.seek(offset)
        header = f.read(16)
        if len(header) < 8:
            return False
        bsize = int.from_bytes(header[0:4], "big")
        btype = header[4:8]
        if bsize == 1:
            if len(header) < 16:
                return False
            bsize = int.from_bytes(header[8:16], "big")
        elif bsize == 0:
            bsize = size - offset
        if bsize < 8:
            return False
        if offset == moov_offset and btype == b"moov":
            return True
        offset += bsize
    return False


def repair_file(path, out_dir):
    size = os.path.getsize(path)
    name = os.path.basename(path)

    with open(path, "rb") as f:
        located = find_moov(f, size)
        if not located:
            return {"name": name, "status": "NO MOOV",
                    "detail": "no index anywhere in this file"}

        moov_off, moov_size = located
        reachable = chain_reaches_moov(f, size, moov_off)

        f.seek(moov_off)
        raw = f.read(min(moov_size, MAX_MOOV))
        if len(raw) < 16:
            return {"name": name, "status": "TRUNCATED",
                    "detail": "index runs past the end of the file"}

        info = parse_moov(raw[8:])

        if not info["chunk_offsets"] or info["sample_total"] <= 0:
            return {"name": name, "status": "NO FRAME TABLE",
                    "detail": "index has no usable chunk table"}

        data_start = min(info["chunk_offsets"])
        total = info["sample_total"]
        frame_start = moov_off - total

        if frame_start < 0:
            return {"name": name, "status": "TOO SHORT",
                    "detail": (f"index expects {total:,} bytes of frames but only "
                               f"{moov_off:,} bytes precede it")}

        preamble = synth_preamble(data_start, total)
        if preamble is None:
            return {"name": name, "status": "BAD LAYOUT",
                    "detail": f"implausible data_start of {data_start}"}

        os.makedirs(out_dir, exist_ok=True)
        stem = os.path.splitext(name)[0]
        out_path = os.path.join(out_dir, f"{stem}_repaired.mp4")

        with open(out_path, "wb") as out:
            out.write(preamble)

            written = 0
            f.seek(frame_start)
            while written < total:
                buf = f.read(min(COPY_CHUNK, total - written))
                if not buf:
                    break
                out.write(buf)
                written += len(buf)

            f.seek(moov_off)
            remaining = moov_size
            while remaining > 0:
                buf = f.read(min(COPY_CHUNK, remaining))
                if not buf:
                    break
                out.write(buf)
                remaining -= len(buf)

    dur = ""
    if info["duration"]:
        m, s = divmod(int(info["duration"]), 60)
        dur = f"{m}m{s:02d}s"

    return {
        "name": name, "status": "REPAIRED", "out": os.path.basename(out_path),
        "detail": (f"index was {'reachable' if reachable else 'UNREACHABLE'} "
                   f"before repair"),
        "duration": dur,
        "size": len(preamble) + total + moov_size,
    }


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__)
        sys.exit(1)

    target = os.path.expanduser(args[0])
    out_dir = None
    for i, a in enumerate(sys.argv):
        if a == "--out" and i + 1 < len(sys.argv):
            out_dir = os.path.expanduser(sys.argv[i + 1])

    if not os.path.exists(target):
        print(f"Error: {target} does not exist.")
        sys.exit(1)

    if os.path.isdir(target):
        files = sorted(os.path.join(target, f) for f in os.listdir(target)
                       if f.lower().endswith((".mp4", ".mov")))
        if out_dir is None:
            out_dir = os.path.join(target, "repaired")
    else:
        files = [target]
        if out_dir is None:
            out_dir = os.path.join(os.path.dirname(target), "repaired")

    if not files:
        print(f"No .mp4 files found in {target}")
        return

    print(f"\nRepairing {len(files)} file(s) -> {out_dir}\n")
    print("=" * 72)

    repaired = 0
    for path in files:
        try:
            r = repair_file(path, out_dir)
        except Exception as e:
            r = {"name": os.path.basename(path), "status": "ERROR",
                 "detail": str(e)}

        if r["status"] == "REPAIRED":
            repaired += 1
            print(f"  ✅ {r['name']}")
            print(f"       -> {r['out']}  "
                  f"({r['size'] / (1024*1024):,.1f} MB, {r['duration']})")
            print(f"       {r['detail']}")
        else:
            print(f"  ❌ {r['name']}  [{r['status']}]")
            print(f"       {r['detail']}")
        print()

    print("=" * 72)
    print(f"\nRepaired {repaired} of {len(files)} file(s).")
    if repaired:
        here = os.path.dirname(os.path.abspath(__file__))
        print(f"\nCheck them with:")
        print(f"    python3 {os.path.join(here, 'validate_mp4.py')} {out_dir}")


if __name__ == "__main__":
    main()
