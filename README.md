# SD Card Video Recovery Toolkit

A set of read-only Python scripts for recovering video from a damaged or
reformatted SD card, written for macOS but usable on Linux.

Built while trying to recover footage from a DJI Osmo Pocket card whose
`/DCIM` folder had vanished. Each tool exists because the previous one hit
a wall, so they're best understood as a sequence of increasingly stubborn
approaches rather than a single program.

**Everything here only ever reads from the card. Nothing writes to it.**

> **Before you start:** stop using the card. Every write reduces what can
> be recovered. Never save recovered files back onto the card you're
> recovering from — write them to your computer's own drive.

## Requirements

Python 3.8 or newer. No third-party packages. On macOS, Python 3 is
already installed.

Reading a raw disk device needs root, so these run under `sudo`.

## Finding your card

**Every example below uses `diskN`. Replace `N` with your card's actual
number, which you must look up — it is not fixed.** The number depends on
what else is attached to the machine and can change between reboots or
even between reinsertions. Pointing these tools at the wrong device wastes
hours scanning something irrelevant.

```bash
diskutil list          # macOS
lsblk                  # Linux
```

Identify your card by **size and format together**. A camera card will be
formatted exFAT or FAT32 and its size will match what's printed on it. Your
Mac's own drive will be APFS — never pick that one.

### Replacing N with your number

`N` is a placeholder. It is not a command you can run. Every time you see
`diskN` in this README, type your own card's number in place of the `N`.

Say `diskutil list` shows this:

```
/dev/disk4 (internal, physical):
   #:                       TYPE NAME              SIZE       IDENTIFIER
   0:     FDisk_partition_scheme                  *63.9 GB    disk4
   1:                 Windows_FAT_32 NO NAME       63.9 GB    disk4s1
```

Your card is **disk4**, so `N` is **4**, and the commands become:

| README says | You type |
| --- | --- |
| `/dev/diskN` | `/dev/disk4` |
| `/dev/diskNs1` | `/dev/disk4s1` |
| `/dev/rdiskN` | `/dev/rdisk4` |
| `/dev/rdiskNs1` | `/dev/rdisk4s1` |

So this line from the quick start:

```bash
sudo python3 fs_identify.py /dev/rdiskNs1
```

is typed as:

```bash
sudo python3 fs_identify.py /dev/rdisk4s1
```

Check the number again each session. Unplugging the card, rebooting, or
attaching another drive can change it.

### Which of the two device names to use

- `/dev/diskN` — the whole card, including space outside any partition
- `/dev/diskNs1` — just the partition holding the filesystem

Some tools want one, some the other; each script's help says which. If a
tool reports "not an exFAT volume", you have most likely given it the whole
card where it wanted the partition, or the other way round.

On macOS, prefer the **raw** device — `/dev/rdiskN`, note the leading `r`.
It's substantially faster for the sequential reads these tools do.

## Quick start

Unmount the card, but leave it physically connected:

```bash
diskutil unmountDisk /dev/diskN
```

Find out what you're actually dealing with:

```bash
sudo python3 fs_identify.py /dev/rdiskNs1
```

## The tools

### Working out what's there

| Script | What it does |
| --- | --- |
| `fs_identify.py` | Reads the boot records and reports what format a device really is. Partition type bytes lie — `0x07` means both NTFS and exFAT — so this checks the actual filesystem, including backup boot sectors when the primary is damaged. |
| `fs_deepscan.py` | Scans every sector for filesystem boot records, including space outside any partition. Finds filesystems left behind by a reformat, then mounts and reads them. Comparable to TestDisk's deeper search, but it validates geometry before reporting, so it doesn't produce pages of false positives. |

### Getting files out

| Script | What it does |
| --- | --- |
| `exfat_recover.py` | The main tool. Walks the exFAT directory tree, sweeps the whole card for orphaned directory entries, and carves raw MP4 data. Recovers original filenames and cluster maps where directory records survive. |
| `mp4_reconstruct.py` | Works backwards from each surviving MP4 index to calculate where its file began, then checks whether a real file header sits at that position. Also reports what every index describes — duration, resolution, recording date — even for footage that's gone. |
| `mp4_forge.py` | For files whose header is destroyed. An index states where its frames began and how many bytes they occupy, so a replacement header of exactly the right size can be synthesised, leaving every offset still pointing at the correct bytes. Grades each result HIGH / MEDIUM / LOW / EMPTY. |

### Fixing what you got

| Script | What it does |
| --- | --- |
| `mp4_repair.py` | For a file whose index is present but unreachable because the box chain is broken. Finds the index by scanning, then rebuilds a valid structure around it. Runs on files already on disk, so it takes seconds. |
| `validate_mp4.py` | Checks whether a recovered file's index points at data actually inside the file. Tells you which files are worth opening rather than making you try dozens. |
| `mp4_frames.py` | Walks the frame chain to find the first byte of wrong data, and reports whether that point sits on a cluster boundary — the signature of a fragmented recording. |
| `inspect_media.py` | Identifies what a single file really is. Useful for camera-specific formats: DJI's `.SCR` files look like video but are single JPEG stills. |

## A typical run

```bash
# 1. What is this thing?
sudo python3 fs_identify.py /dev/rdiskNs1

# 2. What's still listed in the directory tree?
sudo python3 exfat_recover.py /dev/rdiskNs1 --list --all --min-size=0

# 3. Sweep the whole card for deleted directory records
sudo python3 exfat_recover.py /dev/rdiskNs1 --list --scan --all --min-size=0

# 4. If that finds files, extract them
sudo python3 exfat_recover.py /dev/rdiskNs1 ~/Downloads/recovered --scan --all

# 5. If the directory is gone entirely, work from the video indexes
sudo python3 mp4_reconstruct.py /dev/rdiskNs1 --rebuild ~/Downloads/rebuilt
sudo python3 mp4_forge.py /dev/rdiskNs1 --build ~/Downloads/forged

# 6. Sort out what you actually got
python3 mp4_repair.py ~/Downloads/rebuilt
python3 validate_mp4.py ~/Downloads/rebuilt/repaired
```

Recovered folders are created by `sudo`, so take ownership before opening
them:

```bash
sudo chown -R $(whoami) ~/Downloads/recovered
```

## Useful flags

`exfat_recover.py`:

- `--list` — report only, extract nothing
- `--scan` — sweep the whole card for orphaned directory entries
- `--carve` — ignore the filesystem, hunt for raw MP4 data
- `--all` — every file type, not just media
- `--deleted-only` — only entries marked deleted
- `--min-size=N` — skip files under N megabytes
- `--offset=N` — read a filesystem starting N bytes into the device, for
  when the partition device node isn't available

`fs_deepscan.py`:

- `--mount=N` — read the filesystem at byte offset N
- `--extract DIR` — pull its files out
- `--all` — include non-media files

## Things worth knowing

**Fragmentation is the hard limit.** A recording split across
non-contiguous regions can only be reassembled if its cluster map survives
in a directory entry. Without that, tools reading forwards from a file
header will produce a file that plays briefly then breaks. That's a
property of the problem, not a bug — commercial tools hit the same wall.

**A thumbnail is not a recovered video.** Preview software can decode a
single frame from data that is otherwise unusable. Judge recovery by
whether a clip plays start to finish.

**Overwritten data is gone.** Where an index survives but its frames don't,
these tools will tell you what the recording was — duration, resolution,
date — and that no software can bring it back.

**Stop writing to the card immediately.** Every write reduces what's
recoverable.

## Status

Written and tested against synthetic disk images covering each failure
mode, plus one real damaged 128 GB card. That's a narrow basis. Expect
rough edges on other cameras, filesystems and damage patterns.

Contributions and bug reports welcome, especially test cases from cards
these tools handle badly.
