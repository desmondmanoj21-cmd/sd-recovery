#!/usr/bin/env python3
"""
validate_mp4.py — Check whether a recovered MP4's index actually matches its data.

A file can contain a perfectly good moov atom and still report 00:00,
because moov stores ABSOLUTE byte offsets (in stco/co64) pointing at where
the frames sat in the ORIGINAL file. If the file was reassembled with a
different layout, or paired with an index from another recording, those
offsets point outside the file and no player can find any frames.

This reports:
  - the duration the index claims
  - where the index says the frames are
  - whether those locations exist inside this file
  - if they don't, by how much they're off (which tells us if it's fixable)

USAGE:
    python3 validate_mp4.py ~/Downloads/salvaged/salvaged_032.mp4
    python3 validate_mp4.py ~/Downloads/salvaged        (checks whole folder)

No sudo needed. Read-only.
"""

import sys
import os
import struct

CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"udta"}


def read_box_header(f, offset, limit):
    if offset + 8 > limit:
        return None
    f.seek(offset)
    header = f.read(8)
    if len(header) < 8:
        return None
    size = int.from_bytes(header[0:4], "big")
    box_type = header[4:8]
    header_len = 8
    if size == 1:
        ext = f.read(8)
        if len(ext) < 8:
            return None
        size = int.from_bytes(ext, "big")
        header_len = 16
    elif size == 0:
        size = limit - offset
    if size < header_len:
        return None
    return box_type, size, header_len


def walk_boxes(f, start, end, depth=0, found=None):
    """Recursively collect boxes of interest."""
    if found is None:
        found = {}
    offset = start

    while offset < end and depth < 8:
        result = read_box_header(f, offset, end)
        if not result:
            break
        box_type, size, header_len = result

        if box_type in (b"mvhd", b"stco", b"co64", b"stsz", b"tkhd", b"hdlr"):
            f.seek(offset + header_len)
            payload = f.read(min(size - header_len, 8 * 1024 * 1024))
            found.setdefault(box_type, []).append(payload)

        if box_type in CONTAINER_BOXES:
            walk_boxes(f, offset + header_len, offset + size, depth + 1, found)

        offset += size

    return found


def parse_mvhd(payload):
    if len(payload) < 4:
        return None
    version = payload[0]
    try:
        if version == 1:
            timescale = struct.unpack_from(">I", payload, 20)[0]
            duration = struct.unpack_from(">Q", payload, 24)[0]
        else:
            timescale = struct.unpack_from(">I", payload, 12)[0]
            duration = struct.unpack_from(">I", payload, 16)[0]
    except struct.error:
        return None
    if timescale == 0:
        return None
    return timescale, duration, duration / timescale


def parse_stco(payload, is64=False):
    if len(payload) < 8:
        return []
    count = struct.unpack_from(">I", payload, 4)[0]
    offsets = []
    entry = 8 if is64 else 4
    fmt = ">Q" if is64 else ">I"
    max_entries = min(count, (len(payload) - 8) // entry)
    for i in range(max_entries):
        offsets.append(struct.unpack_from(fmt, payload, 8 + i * entry)[0])
    return offsets


def check_file(path):
    size = os.path.getsize(path)
    name = os.path.basename(path)

    with open(path, "rb") as f:
        # Top-level layout
        top = []
        offset = 0
        while offset < size:
            result = read_box_header(f, offset, size)
            if not result:
                break
            box_type, box_size, _ = result
            top.append((box_type.decode("ascii", "replace"), offset, box_size))
            offset += box_size

        top_names = [t[0] for t in top]

        if "moov" not in top_names:
            return {
                "name": name, "size": size, "status": "NO INDEX",
                "detail": "no moov atom in this file",
            }

        moov_entry = next(t for t in top if t[0] == "moov")
        found = walk_boxes(f, moov_entry[1] + 8, moov_entry[1] + moov_entry[2])

    duration = None
    if b"mvhd" in found:
        parsed = parse_mvhd(found[b"mvhd"][0])
        if parsed:
            duration = parsed[2]

    all_offsets = []
    for payload in found.get(b"stco", []):
        all_offsets.extend(parse_stco(payload, is64=False))
    for payload in found.get(b"co64", []):
        all_offsets.extend(parse_stco(payload, is64=True))

    if not all_offsets:
        return {
            "name": name, "size": size, "status": "NO CHUNK TABLE",
            "detail": "index has no stco/co64 offsets",
            "duration": duration,
        }

    lo, hi = min(all_offsets), max(all_offsets)
    in_range = sum(1 for o in all_offsets if 0 <= o < size)
    pct = in_range / len(all_offsets) * 100

    if pct > 99:
        status = "VALID"
        detail = f"all {len(all_offsets):,} chunk offsets fall inside the file"
    elif pct > 0:
        status = "PARTIAL"
        detail = f"only {pct:.0f}% of chunk offsets are inside the file"
    else:
        status = "MISMATCHED"
        overshoot = hi - size
        detail = (f"every chunk offset points outside the file; "
                  f"highest is {overshoot:,} bytes past the end")

    return {
        "name": name, "size": size, "status": status, "detail": detail,
        "duration": duration, "chunks": len(all_offsets),
        "offset_lo": lo, "offset_hi": hi, "pct_in_range": pct,
        "top_boxes": top_names,
    }


def print_result(r, verbose=True):
    icons = {"VALID": "✅", "PARTIAL": "⚠️ ", "MISMATCHED": "❌",
             "NO INDEX": "❌", "NO CHUNK TABLE": "❌", "ERROR": "❌"}
    icon = icons.get(r["status"], "  ")

    dur = ""
    if r.get("duration"):
        m, s = divmod(int(r["duration"]), 60)
        dur = f"  {m}m{s:02d}s"

    print(f"  {icon} {r['name']:<24} {r['size'] / (1024*1024):>9,.1f} MB"
          f"{dur:>10}  {r['status']}")

    if verbose:
        print(f"       {r['detail']}")
        if r.get("chunks"):
            print(f"       frame data expected between byte {r['offset_lo']:,} "
                  f"and {r['offset_hi']:,}")
        if r.get("top_boxes"):
            print(f"       layout: {' '.join(r['top_boxes'][:8])}")
        print()


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(1)

    target = os.path.expanduser(sys.argv[1])

    if os.path.isdir(target):
        files = sorted(
            os.path.join(target, f) for f in os.listdir(target)
            if f.lower().endswith((".mp4", ".mov"))
        )
        if not files:
            print(f"No .mp4 files found in {target}")
            return

        print(f"\nChecking {len(files)} file(s) in {target}\n")
        print("=" * 72)

        results = []
        for path in files:
            try:
                r = check_file(path)
            except Exception as e:
                r = {"name": os.path.basename(path),
                     "size": os.path.getsize(path),
                     "status": "ERROR", "detail": str(e)}
            results.append(r)
            print_result(r, verbose=False)

        print("=" * 72)
        counts = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1

        print("\nSummary:")
        for status, count in sorted(counts.items(), key=lambda x: -x[1]):
            print(f"  {status:<16} {count}")

        valid = [r for r in results if r["status"] == "VALID"]
        if valid:
            print(f"\n  {len(valid)} file(s) have a matching index and should play:")
            for r in sorted(valid, key=lambda x: -x["size"])[:15]:
                dur = ""
                if r.get("duration"):
                    m, s = divmod(int(r["duration"]), 60)
                    dur = f" ({m}m{s:02d}s)"
                print(f"    {r['name']}  {r['size'] / (1024*1024):,.1f} MB{dur}")

        mismatched = [r for r in results if r["status"] == "MISMATCHED"]
        if mismatched:
            print(f"\n  {len(mismatched)} file(s) have an index that doesn't match")
            print("  their data — the file start and the index came from")
            print("  different recordings. These are repairable in principle:")
            print("  the index tells us exactly where its frames should be.")

    else:
        if not os.path.exists(target):
            print(f"Error: {target} does not exist.")
            sys.exit(1)
        print()
        print_result(check_file(target))


if __name__ == "__main__":
    main()
