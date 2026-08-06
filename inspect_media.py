#!/usr/bin/env python3
"""
inspect_media.py — Identify what's actually inside a media file.

VLC showing a frozen frame usually means the video data is fine but the
container is wrong or missing. This reports what the file really is so we
can pick the right fix.

USAGE:
    python3 inspect_media.py ~/Downloads/dji_proxies/SOMEFILE.SCR

No sudo needed. Read-only.
"""

import sys
import os
import struct

NAL_TYPES = {
    1: "non-IDR slice (regular frame)",
    5: "IDR slice (keyframe)",
    6: "SEI (metadata)",
    7: "SPS (sequence parameter set)",
    8: "PPS (picture parameter set)",
    9: "access unit delimiter",
}

HEVC_NAL_TYPES = {
    32: "VPS", 33: "SPS", 34: "PPS", 19: "IDR_W_RADL", 20: "IDR_N_LP",
    1: "TRAIL_R", 0: "TRAIL_N",
}

MP4_BOXES = {
    b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"uuid",
    b"moof", b"mfra", b"meta", b"styp", b"sidx",
}


def hexdump(data, length=64):
    lines = []
    for i in range(0, min(len(data), length), 16):
        chunk = data[i:i + 16]
        hexpart = " ".join(f"{b:02x}" for b in chunk).ljust(47)
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"    {i:08x}  {hexpart}  |{ascii_part}|")
    return "\n".join(lines)


def check_mp4(f, size):
    f.seek(0)
    head = f.read(16)
    if len(head) < 8:
        return None
    if head[4:8] not in MP4_BOXES:
        return None

    boxes = []
    offset = 0
    f.seek(0)
    while offset < size and len(boxes) < 40:
        f.seek(offset)
        header = f.read(16)
        if len(header) < 8:
            break
        box_size = int.from_bytes(header[0:4], "big")
        box_type = header[4:8]
        if box_type not in MP4_BOXES:
            break
        if box_size == 1:
            box_size = int.from_bytes(header[8:16], "big")
        elif box_size == 0:
            box_size = size - offset
        if box_size < 8:
            break
        boxes.append((box_type.decode("ascii", "replace"), offset, box_size))
        offset += box_size

    return boxes


def scan_annexb(f, size, limit=4 * 1024 * 1024):
    """Look for H.264/H.265 Annex B start codes (00 00 01 / 00 00 00 01)."""
    f.seek(0)
    data = f.read(min(limit, size))

    positions = []
    i = 0
    while i < len(data) - 4:
        if data[i] == 0 and data[i + 1] == 0:
            if data[i + 2] == 1:
                positions.append((i, 3))
                i += 3
                continue
            if data[i + 2] == 0 and data[i + 3] == 1:
                positions.append((i, 4))
                i += 4
                continue
        i += 1

    if len(positions) < 3:
        return None, None, None

    h264_counts = {}
    hevc_counts = {}

    for pos, sc_len in positions[:4000]:
        idx = pos + sc_len
        if idx >= len(data):
            break
        byte = data[idx]

        # H.264: forbidden_zero_bit must be 0, type in low 5 bits
        if not (byte & 0x80):
            t = byte & 0x1F
            h264_counts[t] = h264_counts.get(t, 0) + 1

        # H.265: type is bits 1-6 of the first byte
        t2 = (byte >> 1) & 0x3F
        hevc_counts[t2] = hevc_counts.get(t2, 0) + 1

    return positions, h264_counts, hevc_counts


def parse_jpeg_frames(data):
    """
    Walk JPEG structure properly to count complete frames.

    Naively counting FF D8 byte pairs over-counts, because compressed
    image data can contain those bytes by chance. Real JPEG uses byte
    stuffing (FF 00) inside entropy-coded data, so walking the segment
    structure gives a trustworthy count.
    """
    frames = []
    pos = 0
    n = len(data)

    while pos < n - 1:
        # Each frame must begin with SOI
        if not (data[pos] == 0xFF and data[pos + 1] == 0xD8):
            break

        frame_start = pos
        pos += 2
        ended = False

        while pos < n - 1:
            if data[pos] != 0xFF:
                pos += 1
                continue

            marker = data[pos + 1]

            if marker == 0x00 or marker == 0xFF:
                pos += 2                      # stuffed byte or fill
                continue
            if 0xD0 <= marker <= 0xD7:
                pos += 2                      # restart marker
                continue
            if marker == 0xD9:                # EOI — frame complete
                pos += 2
                frames.append((frame_start, pos - frame_start))
                ended = True
                break
            if marker == 0xD8:                # unexpected SOI
                break

            if pos + 4 > n:
                break
            seg_len = int.from_bytes(data[pos + 2:pos + 4], "big")
            if seg_len < 2:
                break

            if marker == 0xDA:                # SOS: entropy data follows
                pos += 2 + seg_len
                while pos < n - 1:            # scan for next real marker
                    if data[pos] == 0xFF:
                        nxt = data[pos + 1]
                        if nxt == 0x00 or (0xD0 <= nxt <= 0xD7):
                            pos += 2
                            continue
                        break
                    pos += 1
                continue

            pos += 2 + seg_len

        if not ended:
            frames.append((frame_start, n - frame_start))
            break

    return frames


def analyse_jpeg(f, size):
    """Count JPEG frames and read the image dimensions."""
    f.seek(0)
    data = f.read(min(size, 64 * 1024 * 1024))

    frames = parse_jpeg_frames(data)

    width = height = None
    i = 2
    while i < len(data) - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            break
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        if seg_len < 2:
            break
        i += 2 + seg_len

    return frames, width, height


def looks_like_annexb(positions, h264_counts, hevc_counts):
    """
    Decide whether Annex B start codes are real video or coincidence.

    Random data (and JPEG quantization tables in particular) contain
    00 00 01 sequences by chance. Real video streams have MANY start
    codes AND carry parameter sets (SPS/PPS, or VPS/SPS for HEVC).
    """
    if not positions or len(positions) < 20:
        return None

    h264_has_params = (h264_counts.get(7, 0) > 0 and h264_counts.get(8, 0) > 0)
    hevc_has_params = (hevc_counts.get(33, 0) > 0 and hevc_counts.get(34, 0) > 0)

    if h264_has_params and not hevc_has_params:
        return "h264"
    if hevc_has_params and not h264_has_params:
        return "hevc"
    if h264_has_params and hevc_has_params:
        h264_slices = h264_counts.get(1, 0) + h264_counts.get(5, 0)
        hevc_slices = hevc_counts.get(1, 0) + hevc_counts.get(19, 0)
        return "h264" if h264_slices >= hevc_slices else "hevc"

    return None


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(1)

    path = os.path.expanduser(sys.argv[1])
    if not os.path.exists(path):
        print(f"Error: {path} does not exist.")
        sys.exit(1)

    size = os.path.getsize(path)

    print("=" * 64)
    print(f"File:  {os.path.basename(path)}")
    print(f"Size:  {size:,} bytes ({size / (1024*1024):.2f} MB)")
    print("=" * 64)

    with open(path, "rb") as f:
        head = f.read(64)
        print("\nFirst 64 bytes:")
        print(hexdump(head))

        verdict = None
        advice = []

        f.seek(0)
        magic = f.read(3)

        # --- JPEG-based? Check this FIRST: JPEG data contains byte
        # --- sequences that can masquerade as video start codes.
        if magic[:2] == b"\xFF\xD8" and magic[2] == 0xFF:
            frames, width, height = analyse_jpeg(f, size)
            dims = f"{width} x {height}" if width else "unknown"

            print(f"\nJPEG data detected.")
            print(f"    Image dimensions: {dims}")
            print(f"    JPEG frames in file: {len(frames)}")

            if len(frames) <= 1:
                verdict = "A single JPEG still image (not video)"
                advice = [
                    "This is one photograph, not a clip. VLC shows still images",
                    "for about 10 seconds by default, which is the 00:09 you saw",
                    "and why it never moved.",
                    "",
                    "To view it properly, rename the extension to .jpg:",
                    "    cd ~/Downloads/dji_proxies",
                    "    for f in *.SCR; do cp \"$f\" \"${f%.SCR}.jpg\"; done",
                    "",
                    "Then open the .jpg files in Preview. DJI writes one of",
                    "these per clip as a preview frame, so they're stills FROM",
                    "your footage rather than the footage itself.",
                ]
            else:
                verdict = f"Motion JPEG — {len(frames)} frames of real video"
                advice = [
                    "This is a sequence of JPEG frames, which IS video.",
                    "It needs wrapping in a container to play properly:",
                    "    ffmpeg -f mjpeg -i FILE.SCR -c copy -r 30 fixed.mp4",
                    "",
                    "Adjust -r if the motion looks too fast or slow.",
                ]

            print("\n" + "=" * 64)
            print("VERDICT")
            print("=" * 64)
            print(f"  {verdict}\n")
            for line in advice:
                print(f"  {line}")
            return

        # --- MP4 container? ---
        boxes = check_mp4(f, size)
        if boxes:
            print("\nMP4/MOV container detected. Top-level boxes:")
            for name, offset, box_size in boxes:
                print(f"    {name:<6} at {offset:>12,}  size {box_size:>12,}")

            box_names = {b[0] for b in boxes}
            covered = sum(b[2] for b in boxes)

            print(f"\n    Boxes account for {covered:,} of {size:,} bytes")

            if "moov" not in box_names:
                verdict = "MP4 container WITHOUT a moov index"
                advice = [
                    "The video data (mdat) is present but the index that tells",
                    "a player where the frames are is missing or truncated.",
                    "This is exactly why it shows a frame then freezes.",
                    "",
                    "Fix: remux with ffmpeg, which can rebuild timing:",
                    "    ffmpeg -i FILE.SCR -c copy fixed.mp4",
                    "If that fails, the untrunc tool can rebuild a moov using",
                    "a known-good file from the same camera as a reference.",
                ]
            else:
                verdict = "MP4 container WITH a moov index"
                advice = [
                    "Structure looks complete. If it still won't play, the",
                    "frame data itself may be damaged, or the codec is one",
                    "your player doesn't support.",
                    "",
                    "Try: ffmpeg -i FILE.SCR -c copy fixed.mp4",
                ]

        else:
            # --- Raw elementary stream? ---
            positions, h264, hevc = scan_annexb(f, size)
            codec_flag = looks_like_annexb(positions, h264 or {}, hevc or {})

            if codec_flag:
                print(f"\nNo MP4 container. Found {len(positions):,} Annex B "
                      f"start codes in the first few MB.")

                if codec_flag == "h264":
                    print("\n  Raw H.264 elementary stream. NAL units seen:")
                    for t, c in sorted(h264.items(), key=lambda x: -x[1]):
                        if t in NAL_TYPES:
                            print(f"    type {t:<3} x{c:<6} {NAL_TYPES[t]}")
                else:
                    print("\n  Raw H.265/HEVC elementary stream. NAL units seen:")
                    for t, c in sorted(hevc.items(), key=lambda x: -x[1]):
                        if t in HEVC_NAL_TYPES:
                            print(f"    type {t:<3} x{c:<6} {HEVC_NAL_TYPES[t]}")

                verdict = f"Raw {codec_flag.upper()} elementary stream (no container)"
                advice = [
                    "This is video data with NO container around it, so there",
                    "are no timestamps and no duration. Players either refuse",
                    "it or show a single frozen frame.",
                    "",
                    "Fix: wrap it in an MP4 container with ffmpeg:",
                    f"    ffmpeg -f {codec_flag} -i FILE.SCR -c copy -r 30 fixed.mp4",
                    "",
                    "The -r 30 assigns 30 fps. If motion looks too fast or slow,",
                    "try -r 24, -r 25, or -r 60 instead.",
                ]
            else:
                if positions:
                    print(f"\n  Found {len(positions)} byte sequences that resemble")
                    print("  video start codes, but with no parameter sets present.")
                    print("  That's almost certainly coincidence, not real video.")

                verdict = "Unrecognised format"
                advice = [
                    "Not a JPEG, not an MP4 container, and not a raw H.264 or",
                    "H.265 stream. Send me the hexdump above and I'll dig in.",
                ]

    print("\n" + "=" * 64)
    print("VERDICT")
    print("=" * 64)
    print(f"  {verdict}\n")
    for line in advice:
        print(f"  {line}")


if __name__ == "__main__":
    main()
