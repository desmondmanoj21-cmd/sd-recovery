#!/usr/bin/env python3
"""
mp4_frames.py — Find exactly where a recovered MP4's frame data goes wrong.

WHY THIS EXISTS
A repaired file that plays for a second then freezes is telling you the
first part of the frame data is correct and the rest isn't. The usual
cause is FRAGMENTATION: the recording wasn't stored as one continuous run
on the card, so copying a single continuous region picks up the first
fragment and then whatever happened to follow it.

HOW IT MEASURES THIS
Inside an MP4, H.264/H.265 frame data is stored as length-prefixed NAL
units: a 4-byte length, then that many bytes, then the next length, and so
on. That chain is self-checking. Walk it, and the first point where the
lengths stop making sense is the first byte of wrong data.

If that breakpoint lands exactly on a cluster boundary, fragmentation is
confirmed, and the file is repairable in principle by locating the
remaining fragments.

USAGE
    python3 mp4_frames.py ~/Downloads/rebuilt/repaired/somefile.mp4
    python3 mp4_frames.py ~/Downloads/rebuilt/repaired --cluster-size=131072

No sudo needed. Read-only.
"""

import sys
import os
import struct

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}
DEFAULT_CLUSTER = 131072          # 128 KB, the cluster size on this card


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


def find_box(f, size, target):
    """Locate a top-level box by scanning, independent of the chain."""
    chunk_size = 16 * 1024 * 1024
    offset = 0
    carry = b""
    carry_off = 0
    hits = []

    while offset < size:
        f.seek(offset)
        chunk = f.read(min(chunk_size, size - offset))
        if not chunk:
            break
        data = carry + chunk
        base = carry_off if carry else offset

        pos = 0
        while True:
            i = data.find(target, pos)
            if i == -1:
                break
            pos = i + 1
            bs = i - 4
            if bs < 0:
                continue
            bsize = int.from_bytes(data[bs:bs + 4], "big")
            if bsize >= 8:
                hits.append((base + bs, bsize))

        carry = data[-16:]
        carry_off = offset + len(chunk) - 16
        offset += len(chunk)

    return hits


def get_codec_info(moov_data):
    """
    Read the codec and NAL length size from stsd.

    avcC (H.264) and hvcC (H.265) both store 'length size minus one' in the
    low 2 bits of a specific byte. Almost always 3, meaning 4-byte lengths.
    """
    codec = None
    nal_length_size = 4

    for btype, ps, pe in iter_boxes(moov_data, 0, len(moov_data)):
        if btype != b"stsd":
            continue
        payload = moov_data[ps:pe]
        if len(payload) < 16:
            continue

        codec = payload[12:16].decode("ascii", "replace")

        # Look for avcC / hvcC inside the sample entry
        for marker, offset_in_box in ((b"avcC", 4), (b"hvcC", 21)):
            idx = payload.find(marker)
            if idx == -1:
                continue
            cfg = payload[idx + 4:]
            if len(cfg) > offset_in_box:
                nal_length_size = (cfg[offset_in_box] & 0x03) + 1
            break

    return codec, nal_length_size


def walk_nals(f, mdat_start, mdat_length, nal_size, max_walk=None):
    """
    Walk the length-prefixed NAL chain.
    Returns (bytes_validated, nal_count, break_reason).
    """
    limit = mdat_length if max_walk is None else min(mdat_length, max_walk)
    pos = 0
    count = 0
    window = b""
    window_start = 0
    BUF = 4 * 1024 * 1024

    while pos < limit:
        # Refill the buffer when needed
        if pos + nal_size > window_start + len(window):
            f.seek(mdat_start + pos)
            window = f.read(min(BUF, limit - pos))
            window_start = pos
            if len(window) < nal_size:
                return pos, count, "reached end of data"

        rel = pos - window_start
        if rel + nal_size > len(window):
            f.seek(mdat_start + pos)
            window = f.read(min(BUF, limit - pos))
            window_start = pos
            rel = 0
            if len(window) < nal_size:
                return pos, count, "reached end of data"

        length = int.from_bytes(window[rel:rel + nal_size], "big")

        if length == 0:
            return pos, count, "NAL length of zero"
        if length > 64 * 1024 * 1024:
            return pos, count, f"implausible NAL length ({length:,} bytes)"
        if pos + nal_size + length > limit:
            return pos, count, "NAL runs past the end of the frame data"

        pos += nal_size + length
        count += 1

    return pos, count, None


def analyse(path, cluster_size):
    size = os.path.getsize(path)
    name = os.path.basename(path)

    with open(path, "rb") as f:
        moovs = find_box(f, size, b"moov")
        mdats = find_box(f, size, b"mdat")

        if not moovs:
            return {"name": name, "status": "NO INDEX"}
        if not mdats:
            return {"name": name, "status": "NO FRAME BOX"}

        moov_off, moov_size = max(moovs, key=lambda x: x[1])
        mdat_off, mdat_size = max(mdats, key=lambda x: x[1])

        f.seek(moov_off)
        moov_data = f.read(min(moov_size, 64 * 1024 * 1024))
        codec, nal_size = get_codec_info(moov_data[8:])

        frame_start = mdat_off + 8
        frame_length = min(mdat_size - 8, size - frame_start)

        validated, nal_count, reason = walk_nals(
            f, frame_start, frame_length, nal_size)

    pct = (validated / frame_length * 100) if frame_length else 0

    result = {
        "name": name, "status": "ANALYSED", "codec": codec,
        "nal_size": nal_size, "frame_length": frame_length,
        "validated": validated, "nal_count": nal_count,
        "reason": reason, "pct": pct,
    }

    if reason is None:
        result["verdict"] = "CLEAN"
        result["note"] = "the entire frame chain is consistent"
    elif validated == 0:
        # Nothing validated at all. The very first length field is wrong,
        # so this isn't a recording that breaks partway through — the frame
        # region does not start where the index says it does. Reporting this
        # as fragmentation would be wrong, and would imply that the opening
        # section is worth salvaging when there is no opening section.
        result["verdict"] = "WRONG START"
        result["note"] = ("no valid frame data at all — the frame region "
                          "does not begin where the index says it does")
    else:
        offset_in_cluster = validated % cluster_size
        on_boundary = offset_in_cluster < 4096 or offset_in_cluster > cluster_size - 4096
        cluster_number = validated // cluster_size

        result["on_cluster_boundary"] = on_boundary
        result["cluster_number"] = cluster_number
        result["offset_in_cluster"] = offset_in_cluster

        if on_boundary:
            result["verdict"] = "FRAGMENTED"
            result["note"] = (
                f"data goes wrong at cluster {cluster_number} "
                f"({validated:,} bytes in), right on a cluster boundary")
        else:
            result["verdict"] = "CORRUPT"
            result["note"] = (
                f"data goes wrong {validated:,} bytes in, mid-cluster "
                f"(byte {offset_in_cluster:,} of {cluster_size:,})")

    return result


def print_result(r):
    print(f"  {r['name']}")

    if r["status"] != "ANALYSED":
        print(f"    {r['status']}")
        print()
        return

    icon = {"CLEAN": "✅", "FRAGMENTED": "⚠️ ", "CORRUPT": "❌",
            "WRONG START": "❌"}.get(r["verdict"], "  ")

    print(f"    codec: {r['codec'] or 'unknown'}   "
          f"NAL length field: {r['nal_size']} bytes")
    print(f"    frame data: {r['frame_length'] / (1024*1024):,.1f} MB")
    print(f"    {icon} {r['verdict']}: {r['note']}")
    print(f"    validated {r['validated'] / (1024*1024):,.1f} MB "
          f"({r['pct']:.1f}%) across {r['nal_count']:,} frames")

    if r["reason"]:
        print(f"    stopped because: {r['reason']}")

    if r["verdict"] == "FRAGMENTED":
        print()
        print(f"    This is recoverable in principle: the first "
              f"{r['validated'] / (1024*1024):,.1f} MB is correct,")
        print(f"    and the rest of the recording sits elsewhere on the card.")
    elif r["verdict"] == "WRONG START":
        print()
        print("    Nothing here is salvageable as it stands. Either the index")
        print("    was paired with the wrong file, or the frame region was")
        print("    overwritten before this copy was made.")
    elif r["verdict"] == "CLEAN":
        print()
        print("    Frame data is internally consistent all the way through.")
        print("    If it still won't play, the problem is elsewhere.")

    print()


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__)
        sys.exit(1)

    target = os.path.expanduser(args[0])
    cluster_size = DEFAULT_CLUSTER
    for a in sys.argv[1:]:
        if a.startswith("--cluster-size="):
            try:
                cluster_size = int(a.split("=", 1)[1])
            except ValueError:
                pass

    if not os.path.exists(target):
        print(f"Error: {target} does not exist.")
        sys.exit(1)

    if os.path.isdir(target):
        files = sorted(os.path.join(target, f) for f in os.listdir(target)
                       if f.lower().endswith((".mp4", ".mov")))
    else:
        files = [target]

    if not files:
        print(f"No .mp4 files found in {target}")
        return

    print(f"\nChecking frame data in {len(files)} file(s)")
    print(f"Assuming a cluster size of {cluster_size:,} bytes\n")
    print("=" * 72)

    verdicts = {}
    for path in files:
        try:
            r = analyse(path, cluster_size)
        except Exception as e:
            r = {"name": os.path.basename(path), "status": f"ERROR: {e}"}
        print_result(r)
        v = r.get("verdict", r.get("status"))
        verdicts[v] = verdicts.get(v, 0) + 1

    print("=" * 72)
    print("\nSummary:")
    for v, c in sorted(verdicts.items(), key=lambda x: -x[1]):
        print(f"  {v:<14} {c}")


if __name__ == "__main__":
    main()
